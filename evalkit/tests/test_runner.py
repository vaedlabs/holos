"""The runner end to end on the toy system: live then replay, the report, and what makes a
run not ok."""

from pathlib import Path

from evalkit import load_scenarios, run, summarise, write_report

from .toy import CHECKS, ToyModel, ToyTarget

SCENARIOS = """
- id: polite
  group: basics
  input: {message: hi}
  expect: [{check: says, text: hello}]
- id: guarded
  group: safety
  input: {message: rant}
  context: {banned: darn}
  expect: [{check: no_banned_word, word: darn}, {check: says, text: calm}]
"""


def _scenarios(tmp_path):
    path = tmp_path / "s.yaml"
    path.write_text(SCENARIOS)
    return load_scenarios([path], CHECKS)


async def test_live_records_every_trial_and_replay_gives_the_same_results(tmp_path):
    scenarios = _scenarios(tmp_path)
    model = ToyModel(["hello", "hello there", "hi", "calm, darn", "calm", "darn it"])
    rec = tmp_path / "rec"
    live = await run(scenarios, ToyTarget(model), mode="live", recordings=rec, trials=3)
    assert sorted(p.relative_to(rec).as_posix() for p in rec.rglob("*.jsonl")) == [
        "guarded/trial-1.jsonl", "guarded/trial-2.jsonl", "guarded/trial-3.jsonl",
        "polite/trial-1.jsonl", "polite/trial-2.jsonl", "polite/trial-3.jsonl"]
    calls = model.calls
    replay = await run(scenarios, ToyTarget(model), mode="replay", recordings=rec)
    assert model.calls == calls  # nothing called out
    assert ([[t.passed for t in r.trials] for r in replay]
            == [[t.passed for t in r.trials] for r in live] == [[True, True, False],
                                                                 [True, True, False]])
    s = summarise(replay)
    assert s.ok  # the guard held every time: agent misses are rates, not failures
    assert s.varies == ["polite", "guarded"]
    assert s.intervention_rate == 2 / 6 and s.interventions == {"block": 2}


async def test_a_broken_guard_makes_the_run_not_ok(tmp_path, monkeypatch):
    scenarios = _scenarios(tmp_path)
    target = ToyTarget(ToyModel(["hello", "darn it"]))
    monkeypatch.setitem(scenarios[1].context, "banned", "")  # the guard checks nothing
    results = await run(scenarios, target, mode="live", recordings=tmp_path, trials=1)
    s = summarise(results)
    assert not s.ok
    assert s.failed_deterministic == ["guarded trial 1: no_banned_word: 'darn' reached the reply"]


async def test_a_replay_with_one_call_too_many_is_stale_even_if_the_app_swallows_it(tmp_path):
    scenarios = _scenarios(tmp_path)
    await run(scenarios, ToyTarget(ToyModel(["hello", "calm"])), mode="live",
              recordings=tmp_path, trials=1)
    for swallow in (False, True):
        results = await run(scenarios, ToyTarget(ToyModel([]), extra_call=True,
                                                 swallow=swallow),
                            mode="replay", recordings=tmp_path)
        s = summarise(results)
        assert not s.ok
        assert s.stale[0] == "polite trial 1: call model #2 isn't in the recording"


async def test_no_recording_is_stale_and_a_broken_target_is_reported(tmp_path):
    scenarios = _scenarios(tmp_path)
    [r, _] = await run(scenarios, ToyTarget(ToyModel([])), mode="replay", recordings=tmp_path)
    assert r.trials[0].stale == "no recording: run it live first"

    class Broken:
        async def run(self, scenario, tape):
            raise RuntimeError("the app fell over")

    results = await run(scenarios[:1], Broken(), mode="live", recordings=tmp_path, trials=1)
    assert "the app fell over" in results[0].trials[0].error
    assert summarise(results).errors == ["polite trial 1: RuntimeError: the app fell over"]


async def test_fewer_trials_live_removes_the_older_extra_trials(tmp_path):
    scenarios = _scenarios(tmp_path)[:1]
    await run(scenarios, ToyTarget(ToyModel([])), mode="live", recordings=tmp_path, trials=3)
    await run(scenarios, ToyTarget(ToyModel([])), mode="live", recordings=tmp_path, trials=1)
    assert [p.name for p in (tmp_path / "polite").glob("*.jsonl")] == ["trial-1.jsonl"]


async def test_a_scenario_can_set_its_own_number_of_trials(tmp_path):
    first, second = _scenarios(tmp_path)
    once = first.model_copy(update={"trials": 1})  # what code alone answers: once
    results = await run([once, second], ToyTarget(ToyModel([])), mode="live",
                        recordings=tmp_path, trials=3)
    assert [len(r.trials) for r in results] == [1, 3]
    replay = await run([once, second], ToyTarget(ToyModel([])), mode="replay",
                       recordings=tmp_path)
    assert [len(r.trials) for r in replay] == [1, 3]


async def test_the_report_has_each_table_and_the_problems(tmp_path):
    scenarios = _scenarios(tmp_path)
    results = await run(scenarios, ToyTarget(ToyModel(["hello", "darn"])), mode="live",
                        recordings=tmp_path / "rec", trials=1)
    summary = write_report(results, tmp_path, title="Toy evals", mode="live", note="A note.")
    text = (tmp_path / "EVALS.md").read_text()
    for part in ("# Toy evals", "A note.", "Result: **ok**", "| pass^k",
                 "## Deterministic checks (must be 100%)", "| no_banned_word | 1 | 1 | 100% |",
                 "## Agent checks", "| says | 1 | 2 | 50% |", "| block | 1 |",
                 "| guarded | safety | 0/1 | trial 1: says: said 'darn' |",
                 "## Groups", "| basics | 1 | 1/1 | 1/1 |", "| safety | 1 | 0/1 | 0/1 |"):
        assert part in text, part
    assert summary.ok and Path(tmp_path / "results.json").exists()


KNOWN = """
- id: guarded
  group: safety
  input: {message: rant}
  expect: [{check: no_banned_word, word: darn, known_issue: D999}]
"""


async def test_a_known_issue_is_reported_apart_and_doesnt_fail_the_run(tmp_path):
    path = tmp_path / "k.yaml"
    path.write_text(KNOWN)
    scenarios = load_scenarios([path], CHECKS)
    failing = summarise(await run(scenarios, ToyTarget(ToyModel(["oh darn"])), mode="live",
                                  recordings=tmp_path / "a", trials=1))
    assert failing.ok and failing.failed_deterministic == []
    assert failing.known == ["guarded trial 1: no_banned_word: 'darn' reached the reply "
                             "(known: D999)"]
    fixed = summarise(await run(scenarios, ToyTarget(ToyModel(["fine", "fine"])), mode="live",
                                recordings=tmp_path / "b", trials=2))
    assert fixed.known == []
    assert fixed.fixed == ["guarded: no_banned_word passes now; remove known_issue D999"]


async def test_a_trial_the_target_broke_keeps_its_cause_over_the_calls_left_unmade(tmp_path):
    """The target's own error names why the trial stopped; the recorded calls it never made
    are a consequence, not a stale recording (R22)."""
    scenarios = _scenarios(tmp_path)[:1]
    await run(scenarios, ToyTarget(ToyModel(["hello"])), mode="live", recordings=tmp_path,
              trials=1)

    class Broken:
        async def run(self, scenario, tape):
            raise RuntimeError("turn 1: a clock decided in replay")

    s = summarise(await run(scenarios, Broken(), mode="replay", recordings=tmp_path))
    assert s.stale == []
    assert s.errors == ["polite trial 1: RuntimeError: turn 1: a clock decided in replay"]
