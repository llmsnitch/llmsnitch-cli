#!/usr/bin/env python3
"""Tests for leaf 1.2: tokens_by_model persistence in hook._finalize /
SubagentStop; codex per-call usage event removal.

Run: python3 tests/test_tokens_by_model.py
"""

import io
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import harness, hook, store, transcript  # noqa: E402
from tests._seams import run, with_tmp  # noqa: E402


def _payload(event, sid="s1", **kw):
    return io.StringIO(json.dumps(dict({"session_id": sid,
                                        "hook_event_name": event}, **kw)))


def _with_tmp_store(fn):
    def body(t, _d, _e):
        (t / "store").mkdir()
        fn(t / "store")
    with_tmp(body, store=True)


_TRANSCRIPT_LINES = [
    {"requestId": "r0", "message": {
        "id": "m0", "model": "claude-opus-5-5",
        "usage": {"input_tokens": 100, "output_tokens": 7,
                  "cache_read_input_tokens": 1000}}},
    {"requestId": "r1", "message": {
        "id": "m1", "model": "claude-fable-5-1",
        "usage": {"input_tokens": 40, "output_tokens": 3,
                  "cache_read_input_tokens": 0}}},
]


def _write_transcript(path):
    with open(path, "w") as f:
        for obj in _TRANSCRIPT_LINES:
            f.write(json.dumps(obj) + "\n")
    return str(path)


def test_finalize_writes_tokens_by_model():
    def body(t):
        tp = _write_transcript(t / "t.jsonl")
        hook.handle("Stop", _payload("Stop", transcript_path=tp, cwd=str(t)))
        want = transcript.usage_from_transcript(tp)
        meta = store.read_meta("s1")
        assert meta.get("tokens_by_model") == want, meta.get("tokens_by_model")
    _with_tmp_store(body)


def test_finalize_keeps_total_and_models():
    def body(t):
        tp = _write_transcript(t / "t.jsonl")
        hook.handle("Stop", _payload("Stop", transcript_path=tp, cwd=str(t)))
        want = transcript.usage_from_transcript(tp)
        meta = store.read_meta("s1")
        assert meta.get("total_tokens") == transcript.total_tokens(want)
        assert meta.get("models") == sorted(want)
    _with_tmp_store(body)


def test_finalize_without_transcript_writes_no_tokens_by_model():
    def body(t):
        hook.handle("Stop", _payload("Stop", cwd=str(t)))
        meta = store.read_meta("s1")
        assert "tokens_by_model" not in meta
    _with_tmp_store(body)


def test_subagent_stop_carries_tokens_by_model():
    def body(t):
        tp = _write_transcript(t / "agent.jsonl")
        hook.handle("SubagentStop", _payload(
            "SubagentStop", agent_id="a1",
            agent_transcript_path=tp))
        want = transcript.usage_from_transcript(tp)
        ev = list(store.iter_events("s1"))[0]
        assert ev.get("tokens_by_model") == want, ev
    _with_tmp_store(body)


def test_codex_ingest_writes_no_usage_events():
    fx = str(_ROOT / "tests" / "fixtures" / "codex-rollout.jsonl")
    r = harness.parse_codex(fx)
    assert r and r["models"], "parse_codex returned nothing"
    usage_evs = [e for e in r["events"] if e.get("event") == "usage"]
    assert not usage_evs, f"{len(usage_evs)} usage event(s) still emitted"


if __name__ == "__main__":
    sys.exit(run(globals()))
