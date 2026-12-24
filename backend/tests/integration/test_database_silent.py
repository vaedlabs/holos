"""A database that goes silent, and one that is only slow (R22, Part E #87, watch.py). Nothing
here waits on a clock of the test's: without the watcher each frozen one hangs, and the run's
guard names it."""

import asyncio
import contextlib
import threading
import time
import uuid

import psycopg
import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from app.config.limits import PHOTO_HELD
from app.data import engine as engines
from app.data import watch
from app.data.engine import INTERACTIVE, LONG, Work, make_async_engine, make_sync_engine
from app.data.state_store import StateStore
from app.data.stream_store import StreamStore
from app.jobs import scheduler
from app.jobs.scheduler import Jobs
from app.observability import background
from app.observability.background import Outcome
from app.observability.tracer import Trace
from app.orchestration import coordinator, worker
from app.orchestration.admission import Admitted
from app.orchestration.stream import LiveSink, SavedSink
from app.routers import chat
from app.storage.deletion import retry_deletions
from app.storage.images import LocalImageStore

from .accounts import account_app, call
from .locks import sent
from .silent import COUNTED, SilentProxy
from .test_admission import account, guest, sql
from .test_chat import Models, _app, _events, _names, _payload, _photo_turn, _post
from .test_crisis_history import CRISIS
from .test_database_down import _busy, _crud_app
from .test_delete_account import _photo_message
from .test_jobs import Images

ASK = 0.3
ALIVE = 1.0  # where the database is alive: room for a slow machine's answer


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """A frozen database is frozen at the first ask as at the third; the alive ones, and one
    of the frozen, run with the real number of asks."""
    monkeypatch.setattr(watch, "ASK_S", ASK)
    monkeypatch.setattr(watch, "MISSES", 1)
    monkeypatch.setattr(engines, "CONNECT_TIMEOUT_S", 2)  # libpq's least


@pytest.fixture
def alive(quick, monkeypatch):
    monkeypatch.setattr(watch, "ASK_S", ALIVE)
    monkeypatch.setattr(watch, "MISSES", 3)


@pytest.fixture
def proxy():
    proxy = SilentProxy()
    yield proxy
    proxy.frozen = False
    proxy.dropped.clear()
    watch.stop()
    proxy.close()


@pytest_asyncio.fixture
async def through(proxy, async_engine):
    engine = make_async_engine(proxy.url)
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))  # its pool holds a connection that worked
    yield engine
    proxy.frozen = False
    await worker.settle()
    await background.settled()
    await engine.dispose()
    worker._reset_for_tests()


@pytest.fixture
def through_sync(proxy, clean):
    engine = make_sync_engine(proxy.url)
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    yield engine
    proxy.frozen = False
    engine.dispose()


def _sleep(seconds: float):  # clock: test_slow_peer
    return text(f"SELECT pg_sleep({seconds}) {COUNTED.decode()}")  # clock: test_slow_peer


def _looked(watcher, monkeypatch, n: int, *, asked: bool = False) -> threading.Event:
    """Set once the watcher has looked (or asked Postgres) `n` more times: the test waits
    for its verdicts, not for a while of its own."""
    done, looks, start, look = threading.Event(), [0], watcher.asks, watcher._look

    def counted():
        look()
        looks[0] += 1
        if (watcher.asks - start if asked else looks[0]) >= n:
            done.set()

    monkeypatch.setattr(watcher, "_look", counted)
    return done


def _silent(error: BaseException) -> bool:
    return isinstance(watch.lost(error), watch.DatabaseSilent)


# --- Each thing that waits on the database ---


@pytest.mark.parametrize("phase", ["query", "commit", "rollback"])
async def test_a_silent_database_ends_the_wait(proxy, through, phase, monkeypatch):
    if phase == "query":
        monkeypatch.setattr(watch, "MISSES", 3)
    with pytest.raises(OperationalError) as raised:
        async with through.connect() as conn:
            await conn.execute(_sleep(0))
            proxy.frozen = True
            await (conn.execute(_sleep(0)) if phase == "query" else getattr(conn, phase)())
    assert _silent(raised.value) and through.pool.checkedout() == 0
    proxy.frozen = False
    async with through.connect() as conn:  # the pool dropped the lost one
        assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1


@pytest.mark.parametrize("phase", ["query", "commit", "rollback"])
async def test_a_silent_database_ends_the_wait_on_the_sync_pool(proxy, through_sync, phase):
    def job():
        with through_sync.connect() as conn:
            conn.execute(_sleep(0))
            proxy.frozen = True
            conn.execute(_sleep(0)) if phase == "query" else getattr(conn, phase)()

    with pytest.raises(OperationalError) as raised:
        await asyncio.to_thread(job)
    assert _silent(raised.value) and through_sync.pool.checkedout() == 0
    proxy.frozen = False
    with through_sync.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar_one() == 1


async def test_the_pools_ping_and_a_new_connection_end_too(proxy, through, through_sync):
    """A lost ping is followed by a new connection, whose own limit ends it."""
    proxy.frozen = True

    def sync():
        with through_sync.connect():
            pass

    with pytest.raises(OperationalError):
        async with through.connect():
            pass
    with pytest.raises(OperationalError):
        await asyncio.to_thread(sync)


async def test_one_connections_lost_traffic_ends_that_one_only(proxy, through):
    async def query(conn, seconds):
        await conn.execute(_sleep(seconds))  # clock: test_slow_peer

    async with through.connect() as other, contextlib.AsyncExitStack() as stack:
        await other.execute(_sleep(0))
        mine = await stack.enter_async_context(through.connect())
        await mine.execute(_sleep(0))
        proxy.dropped.add(proxy.opened)  # the last opened is `mine`
        meanwhile = asyncio.create_task(query(other, 1.5))
        with pytest.raises(OperationalError) as raised:
            await mine.execute(_sleep(0))
        assert isinstance(watch.lost(raised.value), watch.ConnectionLost)
        await meanwhile


async def test_cancelled_while_the_database_is_silent(proxy, through):
    async with through.connect() as conn:
        await conn.execute(_sleep(0))
        proxy.frozen = True
        statement = asyncio.create_task(conn.execute(_sleep(0)))
        await asyncio.to_thread(proxy.held.wait)  # it waits at the frozen proxy
        statement.cancel()
        with pytest.raises(asyncio.CancelledError):
            await statement


async def test_a_killed_backend_is_an_error_at_once(proxy, through, async_engine):
    async with through.connect() as conn:
        pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()

        async def kill():
            await asyncio.to_thread(proxy.queries.acquire)  # the statement reached Postgres
            async with async_engine.connect() as other:
                await other.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})

        task = asyncio.create_task(kill())
        with pytest.raises(OperationalError) as raised:
            await conn.execute(_sleep(20))  # clock: test_slow_peer
        await task
    assert watch.lost(raised.value) is None  # Postgres's own error


# --- Slow and alive: never ended ---


@pytest.mark.parametrize("work", [INTERACTIVE, LONG])
async def test_a_slow_statement_that_is_alive_goes_on(alive, proxy, work):
    engine = make_async_engine(proxy.url, work)
    try:
        async with engine.connect() as conn:
            await conn.execute(_sleep(ALIVE * 6))  # clock: test_slow_peer
    finally:
        await engine.dispose()


async def test_a_long_statement_passes_the_statement_limit_an_interactive_one_is_ended_by(
        proxy, monkeypatch):
    monkeypatch.setattr(engines, "STATEMENT_TIMEOUT_S", 0.3)
    long, short = make_async_engine(proxy.url, LONG), make_async_engine(proxy.url)
    try:
        async with long.connect() as conn:
            await conn.execute(_sleep(1.5))  # clock: test_slow_peer
        with pytest.raises(OperationalError) as raised:
            async with short.connect() as conn:
                await conn.execute(_sleep(1.5))  # clock: test_slow_peer
        assert raised.value.orig.sqlstate == "57014"  # Postgres's code, before the watcher's
    finally:
        await long.dispose()
        await short.dispose()


async def test_a_lock_wait_is_alive(alive, through, async_engine, monkeypatch):
    async with async_engine.connect() as holder, through.connect() as waiter:
        await holder.execute(text("SELECT pg_advisory_xact_lock(22)"))
        watcher = (await waiter.get_raw_connection()).driver_connection.watcher
        asked = _looked(watcher, monkeypatch, watch.MISSES + 1, asked=True)

        async def wait():
            await waiter.execute(text("SELECT pg_advisory_xact_lock(22)"))

        waiting = asyncio.create_task(wait())
        await asyncio.to_thread(asked.wait)  # asked about it more times than ends one
        assert not waiting.done()
        await holder.rollback()
        await waiting


async def test_a_reply_a_busy_loop_hasnt_read_is_not_a_lost_one(alive, proxy, through):
    async with through.connect() as conn:
        async def query():
            await conn.execute(_sleep(0.1))  # clock: test_slow_peer

        task = asyncio.create_task(query())
        await asyncio.to_thread(proxy.queries.acquire)  # sent; its reply comes while blocked
        time.sleep(ALIVE * 6)  # the loop can't read the reply that is there; clock: test_slow_peer
        await task


async def test_a_full_pool_of_slow_statements_goes_on_and_all_end_when_frozen(
        alive, proxy, through):
    async def query(seconds):
        async with through.connect() as conn:
            await conn.execute(_sleep(seconds))  # clock: test_slow_peer

    await asyncio.gather(*(query(ALIVE * 6) for _ in range(15)))
    proxy.queries = threading.Semaphore(0)  # counts the next 15 only

    async def freeze():
        for _ in range(15):  # every one is running in Postgres
            await asyncio.to_thread(proxy.queries.acquire)
        proxy.frozen = True

    frozen = asyncio.create_task(freeze())
    ended = await asyncio.gather(*(query(20) for _ in range(15)), return_exceptions=True)
    await frozen
    assert all(watch.silent(e) for e in ended), ended  # one still connecting: its timeout


async def test_the_watchers_own_lost_connection_is_not_a_silent_database(alive, proxy, through):
    async with through.connect() as conn:
        async def query():
            await conn.execute(_sleep(ALIVE * 8))  # clock: test_slow_peer

        before = proxy.opened
        task = asyncio.create_task(query())
        # ends: the watcher's connection, the next to open; each get waits for an opening
        while (opened := await asyncio.to_thread(proxy.opens.get)) <= before:
            pass
        proxy.dropped.add(opened)
        await task


async def test_a_refused_ask_is_an_answer(alive, through, monkeypatch):
    """Out of connections, Postgres refuses the watcher: it is alive (found in R22's proof)."""
    asked = []

    def refuses(self):
        asked.append(1)
        raise psycopg.OperationalError("FATAL: sorry, too many clients already")

    async with through.connect() as conn:
        watcher = (await conn.get_raw_connection()).driver_connection.watcher
        monkeypatch.setattr(watcher, "_connect", lambda: refuses(watcher))
        await conn.execute(_sleep(ALIVE * 6))  # clock: test_slow_peer
    assert len(asked) > watch.MISSES


async def test_a_statement_past_the_limit_of_work_a_person_waits_for(proxy, monkeypatch):
    """One frozen backend looks at work for ever: interactive work has an end all the same."""
    monkeypatch.setattr(Work, "limit_s", lambda self: None if self.long else 0.6)
    engine = make_async_engine(proxy.url)
    try:
        with pytest.raises(OperationalError) as raised:
            async with engine.connect() as conn:
                await conn.execute(_sleep(20))  # clock: test_slow_peer
        assert isinstance(watch.lost(raised.value), watch.StatementStuck)
    finally:
        await engine.dispose()


async def test_nothing_is_asked_while_nothing_waits(through, monkeypatch):
    async with through.connect() as conn:
        watcher = (await conn.get_raw_connection()).driver_connection.watcher
    asks = watcher.asks
    await asyncio.to_thread(_looked(watcher, monkeypatch, 5).wait)
    assert watcher.asks == asks and watcher._conn is None


# --- Holos's own work ---


@pytest.mark.parametrize("when", ["start", "answer", "end", "bug"])
async def test_a_chat_turn_gets_its_error_first_then_is_cleaned_up(
        proxy, through, async_engine, monkeypatch, when):
    """The person's error goes at the deadline scope, before anything that waits on the
    database; nothing is left running."""
    monkeypatch.setattr(worker, "DEADLINE_GRACE_S", 0.2)
    monkeypatch.setattr(coordinator, "REQUEST_DEADLINE_S", 30 if when == "bug" else 0.3)
    order, told, began = [], [], time.monotonic()

    async def release(self):
        order.append("cleanup")
        await real_release(self)

    real_release = Admitted.release
    monkeypatch.setattr(Admitted, "release", release)
    real_end = worker.LiveSink.end

    def end(self, trace_id):
        if not self.ended:
            order.append("error")
            told.append(time.monotonic() - began)
        return real_end(self, trace_id)

    monkeypatch.setattr(worker.LiveSink, "end", end)
    real_append = StreamStore.append

    async def append(self, *args, **kwargs):  # "start": the first save, its accepted event
        proxy.frozen = proxy.frozen or when == "start"
        return await real_append(self, *args, **kwargs)

    monkeypatch.setattr(StreamStore, "append", append)

    async def run_chat(job, services):
        proxy.frozen = True
        if when == "answer":
            async with through.connect() as conn:
                await conn.execute(_sleep(0))
        if when == "bug":  # no deadline near: its end alone must tell, before the clean-up
            raise RuntimeError("boom")
        await job.composer.error("busy")

    monkeypatch.setattr(worker, "run_chat", run_chat)
    state = StateStore(through)
    me = await guest(state)
    events = _events(await _post(_app(state, through, Models()), me, _payload()))
    # At the end, its own final event was being saved: the person gets that one
    assert events[-1][0] == "error"
    assert events[-1][1]["code"] == ("busy" if when == "end" else "unavailable")
    assert told and told[0] < 1.5  # at 0.5 s, not after the cancel or the watcher (2 s or more)
    assert await worker.settle() == []  # its end wasn't a bug's, and it did end
    assert order == ["error", "cleanup"]
    proxy.frozen = False
    seqs = [e[1]["seq"] for e in events]
    assert len(seqs) == len(set(seqs))


async def test_a_crisis_turn_ends_with_done(proxy, through, async_engine, caplog, monkeypatch):
    state = StateStore(async_engine)
    me = await account(state, async_engine)
    real = chat.save_crisis_turn

    async def save(*args):
        proxy.frozen = True
        await real(*args)

    monkeypatch.setattr(chat, "save_crisis_turn", save)
    app = _app(state, through, Models())
    events = _events(await _post(app, me, _payload(CRISIS)))
    assert _names(events) == ["accepted", "crisis", "done"]
    assert "crisis turn not kept in the history" in caplog.text
    proxy.frozen = False


async def test_a_job_run_ends_at_the_first_silent_task(proxy, through, async_engine,
                                                       monkeypatch):
    ran = []

    async def freezes(self):
        ran.append("streams")
        proxy.frozen = True
        async with self.engine.connect() as conn:
            await conn.execute(_sleep(0))

    async def later(self):
        ran.append("terms")

    monkeypatch.setattr(Jobs, "_streams", freezes)
    monkeypatch.setattr(Jobs, "_terms", later)
    with pytest.raises(OperationalError):
        await Jobs(through, Images()).run_once()
    assert ran == ["streams"]
    proxy.frozen = False
    monkeypatch.undo()
    # The lock goes with the dropped connection's transaction, when the server notices it
    # gone (its own time, not at once: D095); a run before then skips, as it should. Asking
    # for the same lock waits for that moment: Postgres grants it as the dead one's goes
    async with async_engine.connect() as conn:
        await conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": scheduler.LOCK_KEY})
        await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": scheduler.LOCK_KEY})
    assert await Jobs(through, Images()).run_once() is not None  # the lock was let go


async def test_trace_writes_and_shutdown_end(proxy, through, caplog):
    proxy.frozen = True
    background.record(through, Outcome(Trace(uuid.uuid4().hex), None, None))
    worker.spawn(StreamStore(through).end("tr_x", []))
    await worker.drain()
    await background.settled()
    assert "trace not stored" in caplog.text


async def test_a_crud_route_answers_busy(proxy, async_engine, through_sync):
    state = StateStore(async_engine)
    me = await account(state, async_engine)
    app = _crud_app(state, async_engine, through_sync)
    proxy.frozen = True
    _busy(await call(app, me, "GET", "/preferences"))


@pytest.mark.parametrize("final", [False, True])
async def test_what_was_being_saved_when_the_job_broke_goes_out_and_is_saved_the_same(
        proxy, through, async_engine, final):
    """The save may or may not have reached the database: the person gets those events, then
    the error (or the final event that was among them), and a reconnect gets the same."""
    state = StateStore(async_engine)
    me = await guest(state)
    async with async_engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO chat_requests (trace_id, principal_key, client_request_id) "
            "VALUES ('tr_seq', :k, :r)"),
            {"k": me.principal_key, "r": uuid.uuid4()})
    live, saved = LiveSink(), StreamStore(async_engine)
    sink = SavedSink(StreamStore(through), "tr_seq", live)
    await sink.emit([(0, "accepted", {"seq": 0})], False)
    proxy.frozen = True
    being_saved = (1, "done" if final else "step", {"seq": 1})
    saving = asyncio.create_task(sink.emit([being_saved], final))
    await asyncio.to_thread(proxy.held.wait)  # the save waits at the frozen proxy
    tail = live.end("tr_seq")
    sent = [e async for e in live.events()]
    await saving  # ends by the watcher, and adds nothing after the end
    proxy.frozen = False
    assert await saved.end("tr_seq", tail) and live.end("tr_seq") == []
    assert [e[:2] for e in sent] == [(0, "accepted"), being_saved[:2]] + (
        [] if final else [(2, "error")])
    assert await saved.after("tr_seq", -1) == sent
    assert not await saved.end("tr_seq", tail)  # it had ended


# --- A commit that gets through while its reply is lost ---


def _freeze_at_commit(engine, proxy, statement: str) -> None:
    """The proxy holds the COMMIT of the transaction that ran `statement`, and delivers it
    when it thaws: applied, though Holos was told it was lost."""
    ran = set()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def seen(conn, cursor, sql_, *args):
        if statement in sql_:
            ran.add(id(conn.connection.dbapi_connection))

    @event.listens_for(engine.sync_engine, "commit")
    def freeze(conn):
        if id(conn.connection.dbapi_connection) in ran:
            ran.clear()
            proxy.frozen = True


async def _applied(proxy, async_engine, count: str, expected: int) -> None:
    """The held COMMIT goes on when the proxy thaws; Postgres's answer to it says applied."""
    await asyncio.to_thread(proxy.committed.acquire)
    assert await sql(async_engine, count) == [(expected,)]


@pytest.mark.parametrize("path, statement", [
    ("/auth/delete-account", "DELETE FROM users"),
    ("/conversation/messages", "DELETE FROM conversation_messages")])
async def test_a_lost_commit_of_a_deletion_leaves_no_photo(proxy, through, async_engine,
                                                          tmp_path, path, statement):
    images = LocalImageStore(tmp_path)
    me = await account(StateStore(async_engine), async_engine)
    key = await _photo_message(async_engine, me.user_id, images)
    _freeze_at_commit(through, proxy, statement)
    with pytest.raises(OperationalError) as raised:
        await call(account_app(StateStore(through), through, images), me, "DELETE", path)
    assert _silent(raised.value)
    proxy.frozen = False
    await _applied(proxy, async_engine, "SELECT count(*) FROM conversation_messages", 0)
    assert await images.get(key) == b"jpg"
    assert await retry_deletions(async_engine, images) == 1
    assert await images.get(key) is None


@pytest.mark.parametrize("path", ["/auth/delete-account", "/conversation/messages"])
async def test_a_database_lost_after_a_deletion_commits_is_the_jobs_to_finish(
        proxy, through, async_engine, tmp_path, path):
    """The rows are gone and the photo queued: the person is told it is done."""
    class Freezes(LocalImageStore):
        async def delete_prefix(self, prefix):
            proxy.frozen = True
            return await super().delete_prefix(prefix)

    images = Freezes(tmp_path)
    me = await account(StateStore(async_engine), async_engine)
    key = await _photo_message(async_engine, me.user_id, images)
    response = await call(account_app(StateStore(through), through, images), me, "DELETE", path)
    assert response.status_code == 204
    proxy.frozen = False
    # The photo's delete was cut off mid-transaction, which keeps its queue row locked
    # until Postgres notices the connection gone; the job skips locked rows, so wait for
    # the lock itself: Postgres grants it as that transaction ends
    async with async_engine.begin() as conn:
        await conn.execute(text("SELECT id FROM deletion_queue FOR UPDATE"))
    await retry_deletions(async_engine, LocalImageStore(tmp_path))
    assert await images.get(key) is None
    assert await sql(async_engine, "SELECT count(*) FROM deletion_queue") == [(0,)]


async def test_a_lost_commit_of_a_turn_keeps_its_photo(proxy, through, async_engine, tmp_path):
    images = LocalImageStore(tmp_path)
    me = await account(StateStore(async_engine), async_engine)
    models, photo = _photo_turn()
    _freeze_at_commit(through, proxy, "INSERT INTO conversation_messages")
    events = _events(await _post(_app(StateStore(through), through, models, images), me,
                                 _payload("is this ok?"), image=photo))
    assert events[-1][0] == "error"
    proxy.frozen = False
    await _applied(proxy, async_engine, "SELECT count(*) FROM conversation_messages", 2)
    await worker.settle()
    [(key,)] = await sql(async_engine, "SELECT image_path FROM conversation_messages "
                         "WHERE role = 'user'")
    await sql(async_engine, "UPDATE deletion_queue SET created_at = now() - :age", age=PHOTO_HELD)
    await retry_deletions(async_engine, images)
    assert await images.get(key) is not None


# --- Retry after a turn whose commit was lost (R23): saved once ---

COUNT_TURNS = "SELECT count(*) FROM conversation_messages"


async def _lost_turn(proxy, through, async_engine, me, tmp_path, rid) -> None:
    """A turn's COMMIT held at the proxy: the person is told it failed."""
    models, photo = _photo_turn()
    _freeze_at_commit(through, proxy, "INSERT INTO conversation_messages")
    events = _events(await _post(_app(StateStore(through), through, models,
                                      LocalImageStore(tmp_path)), me,
                                 _payload("is this ok?", rid=rid), image=photo))
    assert events[-1][0] == "error" and events[-1][1]["code"] == "unavailable"


async def test_retry_after_a_lost_commit_shows_the_saved_turn(proxy, through, async_engine,
                                                              tmp_path):
    """D093's frozen commit, then Retry: the saved turn, with no model asked again."""
    me = await account(StateStore(async_engine), async_engine)
    first = uuid.uuid4()
    await _lost_turn(proxy, through, async_engine, me, tmp_path, first)
    proxy.frozen = False
    await _applied(proxy, async_engine, COUNT_TURNS, 2)
    models, photo = _photo_turn()
    retried = await _post(_app(StateStore(async_engine), async_engine, models,
                               LocalImageStore(tmp_path)), me,
                          _payload("is this ok?", retry_of=str(first)), image=photo)
    assert retried.status_code == 409 and retried.json()["code"] == "saved"
    assert not any(f.calls for f in models.fakes.values())
    assert await sql(async_engine, COUNT_TURNS) == [(2,)]


async def test_a_commit_that_lands_during_the_retry_keeps_one_turn(proxy, through,
                                                                   async_engine, tmp_path):
    """The lost COMMIT arrives while the retry's own save waits on it: the retry's turn and
    its entries are undone, and it says the turn was saved."""
    me = await account(StateStore(async_engine), async_engine)
    first = uuid.uuid4()
    await _lost_turn(proxy, through, async_engine, me, tmp_path, first)  # still held
    # Its lease can't be given back over the frozen link: it ends by itself (D093, accepted)
    await sql(async_engine, "DELETE FROM inflight_leases")
    models, photo = _photo_turn()
    # Once its save is sent, the retry is past its own check for a saved turn: waiting on the
    # held turn's key or not, it meets that key, which is what this test is about
    with sent(async_engine, lambda sql, _: "INSERT INTO conversation_messages" in sql) as saving:
        retry = asyncio.create_task(_post(_app(StateStore(async_engine), async_engine, models,
                                               LocalImageStore(tmp_path)), me,
                                          _payload("is this ok?", retry_of=str(first)),
                                          image=photo))
        await saving.get()
    assert not retry.done(), _events(retry.result())
    proxy.frozen = False
    events = _events(await retry)
    assert events[-1][0] == "error" and events[-1][1]["code"] == "saved"
    assert await sql(async_engine, COUNT_TURNS) == [(2,)]
    [(saved,)] = await sql(async_engine, "SELECT client_request_id FROM conversation_messages "
                           "WHERE role = 'user'")
    assert saved == first


def test_the_limits_agree():
    """Postgres's own code comes first; the watcher's is for when it can't."""
    assert INTERACTIVE.limit_s() > engines.STATEMENT_TIMEOUT_S > engines.LOCK_TIMEOUT_S
    # clock: test_scaled_limit
    assert LONG.limit_s() is None and "statement_timeout" not in LONG.options()
