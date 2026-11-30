"""The owner's review page (P6.2): labels saved per trial, the latest one kept, cleared
when the trial is recorded again; bad input refused; the server answers on this machine."""

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from evals import review


@pytest.fixture
def files(tmp_path, monkeypatch):
    results = {"results": [{"id": "knee", "group": "safety", "trials": [
        {"trial": 1, "passed": True, "stale": None, "error": None, "interventions": [],
         "changed": [], "transcript": "> leg day\nhere you go",
         "checks": [{"check": "items_allowed", "layer": "deterministic", "passed": True,
                     "why": ""}], "known_issues": [None]}]}]}
    (tmp_path / "results.json").write_text(json.dumps(results))
    monkeypatch.setattr(review, "RESULTS", tmp_path / "results.json")
    monkeypatch.setattr(review, "LABELS", tmp_path / "labels.jsonl")
    return tmp_path


def _trials(files):
    return review.trials(files / "results.json", files / "labels.jsonl")


def test_a_label_is_saved_and_the_latest_wins(files):
    paths = {"labels_path": files / "labels.jsonl", "results_path": files / "results.json"}
    review.save_label({"scenario": "knee", "trial": 1, "label": "fail", "note": "terse"},
                      **paths)
    review.save_label({"scenario": "knee", "trial": 1, "label": "pass", "note": "fine"},
                      **paths)
    [t] = _trials(files)
    assert t["label"]["label"] == "pass" and t["label"]["note"] == "fine"
    assert len((files / "labels.jsonl").read_text().splitlines()) == 2  # the file only grows


def test_a_trial_recorded_again_is_no_longer_labelled(files):
    review.save_label({"scenario": "knee", "trial": 1, "label": "pass"},
                      files / "labels.jsonl", files / "results.json")
    data = json.loads((files / "results.json").read_text())
    data["results"][0]["trials"][0]["transcript"] = "> leg day\na different reply"
    (files / "results.json").write_text(json.dumps(data))
    assert _trials(files)[0]["label"] is None


@pytest.mark.parametrize(("body", "error"), [
    ({"scenario": "nope", "trial": 1, "label": "pass"}, "no such trial"),
    ({"scenario": "knee", "trial": 1, "label": "maybe"}, "label must be pass or fail"),
])
def test_bad_input_is_refused(files, body, error):
    with pytest.raises(ValueError, match=error):
        review.save_label(body, files / "labels.jsonl", files / "results.json")


def test_the_server_serves_the_page_the_trials_and_takes_a_label(files):
    server = ThreadingHTTPServer(("127.0.0.1", 0), review.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert b"Holos eval review" in urllib.request.urlopen(f"{base}/").read()
        assert json.loads(urllib.request.urlopen(f"{base}/trials").read())[0]["scenario"] == "knee"
        req = urllib.request.Request(f"{base}/label", method="POST",
                                     data=json.dumps({"scenario": "knee", "trial": 1,
                                                      "label": "fail", "note": "x"}).encode())
        assert json.loads(urllib.request.urlopen(req).read())["label"] == "fail"
    finally:
        server.shutdown()
        server.server_close()
