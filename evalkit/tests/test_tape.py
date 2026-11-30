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
