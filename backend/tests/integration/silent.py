"""Postgres gone silent: a proxy that keeps every connection open and stops forwarding."""

import asyncio
import queue
import threading

from sqlalchemy.engine import make_url

from app.data.engine import psycopg_url

from .conftest import TEST_URL

_URL = make_url(psycopg_url(TEST_URL)) if TEST_URL else None


# A statement carrying this comment releases `queries` once it is passed on to Postgres
COUNTED = b"/* counted */"


class SilentProxy:
    """On a thread and a loop of its own, so a blocked test loop isn't a frozen database."""

    def __init__(self):
        self.frozen = False
        self.dropped: set[int] = set()  # these connections' traffic only, in order of opening
        self.opened = 0
        # What a test waits for, from its own loop (asyncio.to_thread): no while of its own
        self.held = threading.Event()  # traffic waits at the proxy, frozen or dropped
        self.queries = threading.Semaphore(0)  # one per COUNTED statement sent to Postgres
        self.opens: queue.Queue[int] = queue.Queue()  # each new connection's number
        self.committed = threading.Semaphore(0)  # Postgres answered a COMMIT the proxy held
        self._commits: set[int] = set()  # connections whose held COMMIT awaits its answer
        # Once the app hangs up, the loop no longer holds a link's task (its socket's reader
        # is removed, Postgres's protocol holds its reader weakly); unheld, garbage collection
        # destroys it while it waits for Postgres's answer, and its streams unclosed
        self._links: set[asyncio.Task] = set()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True)
        self._thread.start()
        assert self._ready.wait(5)

    @property
    def url(self) -> str:
        return _URL.set(host="127.0.0.1", port=self.port).render_as_string(False)

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(5)

    async def _serve(self) -> None:
        self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
        server = await asyncio.start_server(self._open, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        self._ready.set()
        await self._stop.wait()
        server.close()

    async def _open(self, reader, writer) -> None:
        self.opened += 1
        number = self.opened
        self.opens.put(number)
        task = asyncio.current_task()
        self._links.add(task)
        far = None
        try:
            far_reader, far = await asyncio.open_connection(_URL.host or "localhost",
                                                            _URL.port or 5432)
            await asyncio.gather(self._pipe(reader, far, number, up=True),
                                 self._pipe(far_reader, writer, number))
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            for end in (writer, far):
                if end is not None:
                    end.close()
            self._links.discard(task)

    async def _pipe(self, reader, writer, number, up=False) -> None:
        try:
            while data := await reader.read(65536):
                if not up and number in self._commits:  # in order: the COMMIT was applied
                    self._commits.discard(number)
                    self.committed.release()
                while self.frozen or number in self.dropped:
                    self.held.set()
                    if up and b"COMMIT" in data:
                        self._commits.add(number)
                    await asyncio.sleep(0.01)  # clock: test_slow_peer
                writer.write(data)
                await writer.drain()
                if up and COUNTED in data:
                    self.queries.release()
        finally:
            if up and writer.can_write_eof():  # the app hung up: Postgres still answers
                writer.write_eof()  # what it was sent, then closes its end
            else:
                writer.close()
