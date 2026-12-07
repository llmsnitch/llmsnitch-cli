#!/usr/bin/env python3
"""Tests for leaf 1.3: historical re-pricing of stored sessions.

Run: python3 tests/test_reprice.py
"""

import io
import json
import os
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import hook, reprice, store  # noqa: E402
from tests._seams import run, with_tmp  # noqa: E402

M = 1_000_000
NOW = time.time()


def _with_store(fn):
    def body(t, _d, _e):
        (t / "store").mkdir()
        fn(t)
    with_tmp(body, store=True)


def _seed(t, sid, meta=None, evs=()):
    """Write session under t/store/sessions/."""
    d = t / "store" / "sessions" / sid
    d.mkdir(parents=True, mode=0o700, exist_ok=True)
    if meta is not None:
        p = d / "meta.json"
        p.write_text(json.dumps(meta))
        os.chmod(p, 0o600)
    if evs:
        p = d / "events.ndjson"
        with open(str(p), "a") as f:
            for ev in evs:
                f.write(json.dumps(ev) + "\n")
        os.chmod(p, 0o600)


def _tr(path, model, **usage):
    """Write a single-line JSONL transcript fixture."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(json.dumps({"type": "assistant", "requestId": "r1", "message": {
            "id": "m1", "model": model, "usage": usage}}) + "\n")


def _payload(event, sid="s1", **kw):
    return io.StringIO(json.dumps(dict({"session_id": sid, "hook_event_name": event}, **kw)))


# ── find_transcripts: main via meta transcript_path ────────────────────────

def test_find_via_meta_transcript_path():
    def body(t):
        P = str(t / "proj")
        custom = str(t / "elsewhere" / "main.jsonl")
        _tr(custom, "claude-sonnet-4-6", input_tokens=M)
        _seed(t, "sid1", {"transcript_path": custom})
        meta = store.read_meta("sid1")
        main, subs = reprice.find_transcripts("sid1", meta, projects_root=P)
        assert main is not None and str(main) == custom, f"main={main}"
        assert subs == [], subs
    _with_store(body)


# ── find_transcripts: main via glob ───────────────────────────────────────

def test_find_via_glob():
    def body(t):
        P = str(t / "proj")
        sid = "aabbccdd-0001"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        _seed(t, sid, {"cost_usd": 5.0})
        meta = store.read_meta(sid)
        main, subs = reprice.find_transcripts(sid, meta, projects_root=P)
        assert main is not None and main.name == f"{sid}.jsonl", f"main={main}"
    _with_store(body)


# ── find_transcripts: nested subagent dirs ────────────────────────────────

def test_find_subagents_nested():
    def body(t):
        P = str(t / "proj")
        sid = "aabbccdd-0002"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        sub1 = str(t / "proj" / "-w-x" / sid / "subagents" / "agent-x1.jsonl")
        sub2 = str(t / "proj" / "-w-x" / sid / "subagents" / "wf1" / "agent-y2.jsonl")
        _tr(sub1, "claude-haiku-4-5", output_tokens=M)
        _tr(sub2, "claude-haiku-4-5", output_tokens=M)
        _seed(t, sid, {"cost_usd": 99.0})
        meta = store.read_meta(sid)
        _, subs = reprice.find_transcripts(sid, meta, projects_root=P)
        assert len(subs) == 2, f"expected 2 subagents, got {subs}"
        # sorted means direct-child before nested (a before w)
        assert subs[0].name == "agent-x1.jsonl" and subs[1].name == "agent-y2.jsonl"
    _with_store(body)


# ── backfill skipped when SubagentStop rows carry cost_usd ────────────────

def test_backfill_skipped_when_live_subagent_rows():
    def body(t):
        P = str(t / "proj")
        sid = "bbbbcccc-0001"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        sub = str(t / "proj" / "-w-x" / sid / "subagents" / "agent-z.jsonl")
        _tr(sub, "claude-opus-5-5", input_tokens=M)
        _seed(t, sid, {"cost_usd": 20.0},
              [{"ts": NOW - 10, "event": "SubagentStop", "cost_usd": 3.0, "tokens": 100}])
        out = io.StringIO()
        rc = reprice.cmd_reprice(["--since", "1d"], out, projects_root=P)
        assert rc == 0, rc
        ma = store.read_meta(sid)
        # subagent backfill must NOT be written because live SubagentStop rows exist
        assert "subagent_cost_usd" not in ma, f"unexpected backfill: {ma}"
    _with_store(body)


# ── dry-run writes nothing ────────────────────────────────────────────────

def test_dry_run_does_not_write():
    def body(t):
        P = str(t / "proj")
        sid = "ccccdddd-0001"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        _seed(t, sid, {"cost_usd": 999.0, "started_at": NOW - 60})
        out = io.StringIO()
        rc = reprice.cmd_reprice(["--dry-run", "--since", "1d"], out, projects_root=P)
        assert rc == 0
        # meta must be unchanged
        assert store.read_meta(sid)["cost_usd"] == 999.0
    _with_store(body)


# ── window filtering ──────────────────────────────────────────────────────

def test_window_excludes_old_sessions():
    def body(t):
        P = str(t / "proj")
        sid_new = "eeeeffff-0001"
        sid_old = "eeeeffff-0002"
        tr_new = str(t / "proj" / "-w" / f"{sid_new}.jsonl")
        tr_old = str(t / "proj" / "-w" / f"{sid_old}.jsonl")
        _tr(tr_new, "claude-sonnet-4-6", input_tokens=M)
        _tr(tr_old, "claude-sonnet-4-6", input_tokens=M)
        _seed(t, sid_new, {"cost_usd": 50.0, "started_at": NOW - 3600})
        _seed(t, sid_old, {"cost_usd": 50.0, "started_at": NOW - 3 * 86400})
        out = io.StringIO()
        reprice.cmd_reprice(["--since", "1d"], out, projects_root=P)
        assert store.read_meta(sid_new)["cost_usd"] != 50.0, "new session must be repriced"
        assert store.read_meta(sid_old)["cost_usd"] == 50.0, "old session must be untouched"
    _with_store(body)


# ── non-claude harness is skipped ─────────────────────────────────────────

def test_non_claude_harness_untouched():
    def body(t):
        P = str(t / "proj")
        sid = "ffffaaaa-0001"
        tr_path = str(t / "proj" / "-w" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        meta = {"harness": "codex", "cost_usd": 77.0, "started_at": NOW - 60}
        _seed(t, sid, meta)
        out = io.StringIO()
        reprice.cmd_reprice(["--since", "1d"], out, projects_root=P)
        assert store.read_meta(sid)["cost_usd"] == 77.0, "codex session must be untouched"
    _with_store(body)


# ── missing transcript is reported and session untouched ──────────────────

def test_missing_transcript_counted():
    def body(t):
        P = str(t / "proj")
        sid = "aaaabbbb-0001"
        # no transcript created — directory doesn't exist in P
        _seed(t, sid, {"cost_usd": 42.0, "started_at": NOW - 60})
        out = io.StringIO()
        rc = reprice.cmd_reprice(["--since", "1d"], out, projects_root=P)
        assert rc == 0
        assert "no transcript" in out.getvalue(), out.getvalue()
        assert store.read_meta(sid)["cost_usd"] == 42.0, "meta must be untouched"
    _with_store(body)


# ── idempotency ───────────────────────────────────────────────────────────

def test_idempotent_second_run():
    def body(t):
        P = str(t / "proj")
        sid = "11112222-0001"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        _seed(t, sid, {"cost_usd": 99.0, "started_at": NOW - 60})
        reprice.cmd_reprice(["--since", "1d"], io.StringIO(), projects_root=P)
        after_first = json.dumps(store.read_meta(sid), sort_keys=True)
        reprice.cmd_reprice(["--since", "1d"], io.StringIO(), projects_root=P)
        after_second = json.dumps(store.read_meta(sid), sort_keys=True)
        assert after_first == after_second, "second run must not change meta"
    _with_store(body)


# ── stale cost_note is removed after reprice ──────────────────────────────

def test_stale_cost_note_removed():
    def body(t):
        P = str(t / "proj")
        sid = "33334444-0001"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        # seed with stale cost_note from an old unknown-model run
        _seed(t, sid, {"cost_usd": 0.0, "cost_note": "unknown model priced at sonnet tier",
                        "started_at": NOW - 60})
        reprice.cmd_reprice(["--since", "1d"], io.StringIO(), projects_root=P)
        ma = store.read_meta(sid)
        assert "cost_note" not in ma, f"stale cost_note must be removed: {ma}"
    _with_store(body)


# ── other meta keys are preserved ─────────────────────────────────────────

def test_meta_keys_preserved():
    def body(t):
        P = str(t / "proj")
        sid = "55556666-0001"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        _seed(t, sid, {"cost_usd": 99.0, "cwd": "/my/project",
                        "started_at": NOW - 60, "custom_key": "must-survive"})
        reprice.cmd_reprice(["--since", "1d"], io.StringIO(), projects_root=P)
        ma = store.read_meta(sid)
        assert ma.get("cwd") == "/my/project", ma
        assert ma.get("custom_key") == "must-survive", ma
    _with_store(body)


# ── files stay 0600 after write_meta ─────────────────────────────────────

def test_meta_file_stays_0600():
    def body(t):
        P = str(t / "proj")
        sid = "77778888-0001"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        _seed(t, sid, {"cost_usd": 99.0, "started_at": NOW - 60})
        reprice.cmd_reprice(["--since", "1d"], io.StringIO(), projects_root=P)
        p = t / "store" / "sessions" / sid / "meta.json"
        mode = oct(p.stat().st_mode & 0o777)
        assert mode == "0o600", f"meta.json mode {mode}"
    _with_store(body)


# ── Stop hook persists transcript_path ────────────────────────────────────

def test_stop_persists_transcript_path():
    def body(t):
        P = str(t / "proj")
        tr_path = str(t / "proj" / "-w-x" / "session1.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        hook.handle("Stop", _payload("Stop", sid="session1",
                                      transcript_path=tr_path, cwd="/w/x"))
        assert store.read_meta("session1").get("transcript_path") == tr_path
    _with_store(body)


# ── summarize uses meta subagent backfill ─────────────────────────────────

def test_summarize_uses_backfill():
    def body(t):
        P = str(t / "proj")
        sid = "99990000-0001"
        tr_path = str(t / "proj" / "-w-x" / f"{sid}.jsonl")
        _tr(tr_path, "claude-sonnet-4-6", input_tokens=M)
        sub1 = str(t / "proj" / "-w-x" / sid / "subagents" / "agent-a.jsonl")
        _tr(sub1, "claude-haiku-4-5", output_tokens=M)
        _seed(t, sid, {"cost_usd": 99.0, "started_at": NOW - 60})
        reprice.cmd_reprice(["--since", "1d"], io.StringIO(), projects_root=P)
        s = store.summarize(sid)
        # meta cost_usd = 3.0 (sonnet input 1M), subagent backfill = 5.0 (haiku output 1M)
        assert s["cost_usd"] is not None
        assert abs(s["cost_usd"] - 8.0) < 1e-6, f"expected 8.0, got {s['cost_usd']}"
    _with_store(body)


# ── bad / unknown args → exit 2 ───────────────────────────────────────────

def test_bad_since_exits_2():
    def body(t):
        out = io.StringIO()
        rc = reprice.cmd_reprice(["--since", "xyz"], out, projects_root=str(t))
        assert rc == 2
        assert "[ERROR]" in out.getvalue()
    _with_store(body)


def test_unknown_arg_exits_2():
    def body(t):
        out = io.StringIO()
        rc = reprice.cmd_reprice(["--bogus"], out, projects_root=str(t))
        assert rc == 2
        assert "[ERROR]" in out.getvalue()
    _with_store(body)


if __name__ == "__main__":
    import sys
    sys.exit(run(globals()))
