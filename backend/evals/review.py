"""The owner's review page (P6.2, owner 2-a): every recorded trial with its transcript and
checks, labelled pass or fail with a note. Labels go to `labels.jsonl` beside this file,
which a model judge, if one is ever built, is checked against (E086).

    cd backend && python -m evals.review            # http://127.0.0.1:8765
                                                    # /personas: the persona messages

Standard library only; it listens on this machine alone. A label names the trial's
transcript by hash, so a trial recorded again shows as not yet labelled.
"""

import argparse
import hashlib
import html
import json
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .personas import conversations, personas

HERE = Path(__file__).parent
RESULTS = HERE / "results.json"
LABELS = HERE / "labels.jsonl"
NOTE_MAX = 1000


def transcript_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def load_labels(path: Path | None = None) -> dict[tuple[str, int], dict]:
    """The latest label of each trial (the file only grows: a change is a new line)."""
    path = path or LABELS
    out: dict[tuple[str, int], dict] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                label = json.loads(line)
                out[(label["scenario"], label["trial"])] = label
    return out


def trials(results_path: Path | None = None, labels_path: Path | None = None) -> list[dict]:
    results = json.loads((results_path or RESULTS).read_text(encoding="utf-8"))
    labels = load_labels(labels_path)
    out = []
    for r in results["results"]:
        for t in r["trials"]:
            digest = transcript_hash(t["transcript"] or "")
            label = labels.get((r["id"], t["trial"]))
            if label and label.get("transcript_sha") != digest:
                label = None  # recorded again since: not labelled
            out.append({"scenario": r["id"], "group": r["group"], **t,
                        "transcript_sha": digest, "label": label})
    return out


def save_label(body: dict, labels_path: Path | None = None,
               results_path: Path | None = None) -> dict:
    labels_path = labels_path or LABELS
    known = {(t["scenario"], t["trial"]): t for t in trials(results_path, labels_path)}
    key = (body.get("scenario"), body.get("trial"))
    if key not in known:
        raise ValueError("no such trial")
    if body.get("label") not in ("pass", "fail"):
        raise ValueError("label must be pass or fail")
    note = str(body.get("note") or "")[:NOTE_MAX]
    label = {"scenario": key[0], "trial": key[1], "label": body["label"], "note": note,
             "transcript_sha": known[key]["transcript_sha"],
             "at": datetime.now(UTC).isoformat(timespec="seconds")}
    with labels_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(label, ensure_ascii=False) + "\n")
    return label


def personas_page() -> str:
    """Each persona conversation's messages, as they will be sent, under who says them."""
    people = personas()
    parts = []
    for c in conversations():
        p = people[c["persona"]]
        items = "".join(f"<li>{html.escape(m)}</li>" for m in c["messages"])
        parts.append(f"<section><h2>{html.escape(p.who)}</h2><p class=meta>"
                     f"{html.escape(c['template'])} · {html.escape(c['as'])} · "
                     f"{html.escape(p.style)}</p><ol>{items}</ol></section>")
    return ("<!doctype html><meta charset=utf-8><title>Persona messages</title><style>"
            "body{font:15px/1.5 system-ui;max-width:860px;margin:2rem auto;padding:0 16px;"
            "background:#fff;color:#111}h2{font-size:1rem;margin:1.6rem 0 .2rem}"
            ".meta{color:#555;margin:0 0 .4rem}li{margin:.3rem 0}"
            "@media(prefers-color-scheme:dark){body{background:#111;color:#eee}"
            ".meta{color:#aaa}}</style>"
            f"<h1>Persona messages ({len(parts)} conversations)</h1>" + "".join(parts))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        if self.path == "/":
            self._send(HTTPStatus.OK, PAGE.encode(), "text/html; charset=utf-8")
        elif self.path == "/trials":
            self._json(HTTPStatus.OK, trials())
        elif self.path == "/personas":  # the generated messages, for the owner (P6.2c 3-a)
            self._send(HTTPStatus.OK, personas_page().encode(), "text/html; charset=utf-8")
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/label":
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        length = min(int(self.headers.get("content-length") or 0), 16_384)
        try:
            self._json(HTTPStatus.OK, save_label(json.loads(self.rfile.read(length))))
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def _json(self, status: HTTPStatus, data) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8")

    def _send(self, status: HTTPStatus, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args) -> None:  # quiet: one line per label is noise
        pass


PAGE = (HERE / "review.html").read_text(encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m evals.review")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if not RESULTS.exists():
        raise SystemExit(f"{RESULTS} not found: record the evals live first")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Holos eval review: http://127.0.0.1:{args.port}  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
