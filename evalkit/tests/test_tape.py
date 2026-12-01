"""Recording and replay: a replay never calls out; a call the recording doesn't have, or
one it has that isn't made, is stale; a recorded failure fails again."""

import asyncio

import pytest

from evalkit import RecordedFailure, Recorder, Replayer, Stale


async def _answer(text):
    return {"text": text}


async def test_a_replay_gives_back_what_was_recorded_without_calling_out(tmp_path):
    rec = Recorder()
    await rec.call("router", lambda: _answer("physical"))
    await rec.call("coach", lambda: _answer("plan 1"))
    await rec.call("coach", lambda: _answer("plan 2"))
    rec.save(tmp_path / "t.jsonl")

    async def never():
        raise AssertionError("replay called out")

    rep = Replayer.load(tmp_path / "t.jsonl")
    assert await rep.call("router", never) == {"text": "physical"}
    assert await rep.call("coach", never) == {"text": "plan 1"}
    assert await rep.call("coach", never) == {"text": "plan 2"}
    rep.finish()
    assert rep.problem is None


async def test_calls_of_different_kinds_may_come_back_in_any_order():
    rep = Replayer([{"kind": "a", "n": 1, "result": {"x": 1}},
                    {"kind": "b", "n": 1, "result": {"x": 2}}])
    results = await asyncio.gather(rep.call("b", None), rep.call("a", None))
    assert results == [{"x": 2}, {"x": 1}]
    rep.finish()
    assert rep.problem is None


async def test_a_call_the_recording_lacks_is_stale():
    rep = Replayer([{"kind": "a", "n": 1, "result": {}}])
    await rep.call("a", None)
    with pytest.raises(Stale, match="call a #2"):
        await rep.call("a", None)
    assert "call a #2" in rep.problem


async def test_a_recorded_call_never_made_is_stale():
    rep = Replayer([{"kind": "a", "n": 1, "result": {}}, {"kind": "b", "n": 1, "result": {}}])
    await rep.call("a", None)
    rep.finish()
    assert rep.problem == "recorded calls not made: b x1"


async def test_a_call_that_failed_live_fails_the_same_way_in_replay(tmp_path):
    async def broken():
        raise TimeoutError("took too long")

    rec = Recorder()
    with pytest.raises(TimeoutError):
        await rec.call("coach", broken)
    rec.save(tmp_path / "t.jsonl")
    with pytest.raises(RecordedFailure, match="coach: TimeoutError: took too long"):
        await Replayer.load(tmp_path / "t.jsonl").call("coach", None)


async def test_a_changed_request_is_noted_not_stale():
    rep = Replayer([{"kind": "a", "n": 1, "digest": "old", "result": {}}])
    await rep.call("a", None, digest="new")
    rep.finish()
    assert rep.changed == ["a #1"] and rep.problem is None


async def test_a_replay_keeps_the_recorded_key_order(tmp_path):
    """Found in P6.1: sorted keys gave a tool's arguments back in another order."""
    rec = Recorder()
    await rec.call("coach", lambda: _answer_with({"meal": "lunch", "foods": [], "at": None}))
    rec.save(tmp_path / "t.jsonl")
    got = await Replayer.load(tmp_path / "t.jsonl").call("coach", None)
    assert list(got) == ["meal", "foods", "at"]


async def _answer_with(data):
    return data


class _Cause(Exception):
    cause = "no_first_output"


async def _held(release: asyncio.Event, text: str):
    await release.wait()
    return {"text": text}


async def _race(rec: Recorder, winner: str) -> None:
    """A first call and its backup side by side, as a system's hedge runs them: the one
    named answers, the other is cut off. Driven by events, not by time."""
    first_go, backup_go = asyncio.Event(), asyncio.Event()
    first = asyncio.create_task(rec.call("router", lambda: _held(first_go, "first")))
    backup = asyncio.create_task(rec.call("router", lambda: _held(backup_go, "backup")))
    await asyncio.sleep(0)  # both started
    (first_go if winner == "first" else backup_go).set()
    won, lost = (first, backup) if winner == "first" else (backup, first)
    await won
    lost.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lost


async def test_a_call_cut_off_live_is_recorded_and_replayed_by_its_code(tmp_path):
    rec = Recorder()
    await _race(rec, winner="backup")
    rec.save(tmp_path / "t.jsonl")
    rep = Replayer.load(tmp_path / "t.jsonl")
    with pytest.raises(RecordedFailure) as cut:
        await rep.call("router", None)  # the first call, started first, cut off
    assert cut.value.error_type == RecordedFailure.CANCELLED
    assert await rep.call("router", None) == {"text": "backup"}
    rep.finish()
    assert rep.problem is None


async def test_a_backup_that_lost_its_race_is_not_handed_to_the_next_call(tmp_path):
    rec = Recorder()
    await _race(rec, winner="first")
    await rec.call("router", lambda: _answer("next turn"))
    rec.save(tmp_path / "t.jsonl")
    rep = Replayer.load(tmp_path / "t.jsonl")
    assert await rep.call("router", None) == {"text": "first"}
    assert await rep.call("router", None) == {"text": "next turn"}
    rep.finish()
    assert rep.problem is None


async def test_two_calls_both_cut_off_fail_twice_then_the_next_turn_answers():
    rec = Recorder()
    for _ in range(2):
        task = asyncio.create_task(rec.call("router", lambda: _held(asyncio.Event(), "x")))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await rec.call("router", lambda: _answer("next turn"))
    rep = Replayer(rec.entries)
    for _ in range(2):
        with pytest.raises(RecordedFailure):
            await rep.call("router", None)
    assert await rep.call("router", None) == {"text": "next turn"}


async def test_a_failures_cause_code_is_kept():
    async def stalled():
        raise _Cause("no output")

    rec = Recorder()
    with pytest.raises(_Cause):
        await rec.call("coach", stalled)
    with pytest.raises(RecordedFailure) as failed:
        await Replayer(rec.entries).call("coach", None)
    assert failed.value.cause == "no_first_output"


async def test_calls_of_one_kind_side_by_side_are_matched_by_what_they_ask():
    """Two coaches' replies read side by side: in replay they may start in the other order."""
    rep = Replayer([{"kind": "reader", "n": 1, "digest": "physical", "result": {"x": "p"}},
                    {"kind": "reader", "n": 2, "digest": "nutrition", "result": {"x": "n"}}])
    assert await rep.call("reader", None, digest="nutrition") == {"x": "n"}
    assert await rep.call("reader", None, digest="physical") == {"x": "p"}
    rep.finish()
    assert rep.problem is None and rep.changed == []


async def test_a_changed_request_takes_the_next_recorded_one_and_says_so():
    rep = Replayer([{"kind": "reader", "n": 1, "digest": "old", "result": {"x": 1}}])
    assert await rep.call("reader", None, digest="new") == {"x": 1}
    assert rep.changed == ["reader #1"]
