#!/usr/bin/env python3
"""Tests for leaf 1.1.1: PostToolUseFailure, PermissionDenied, SubagentStop
capture; agent attribution; tool_use_id; health formula; hook_coverage;
cmd_check coverage warning.

Run: python3 tests/test_signals.py
"""

import io
import json
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import gate, hook, setup_cmd, store, transcript  # noqa: E402
from tests._seams import with_tmp  # noqa: E402

SECRET = "sk-abcdefghijklmnop1234"


def _payload(event, sid="s1", **kw):
    return io.StringIO(json.dumps(dict({"session_id": sid,
                                        "hook_event_name": event}, **kw)))


def _with_tmp_store(fn):
    def body(t, _d, _e):
        (t / "store").mkdir()
        fn(t / "store")
    with_tmp(body, store=True)


# ── hooks_block shape ──────────────────────────────────────────────────────────

def test_new_events_in_events_tuple():
    for ev in ("PostToolUseFailure", "PermissionDenied", "SubagentStop"):
        assert ev in setup_cmd._EVENTS, ev


def test_hooks_block_all_events_present():
    block = setup_cmd.hooks_block()
    for ev in setup_cmd._EVENTS:
        assert ev in block, ev


def test_hooks_block_matcher_on_tool_events():
    block = setup_cmd.hooks_block()
    for ev in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionDenied"):
        assert block[ev][0].get("matcher") == "*", f"{ev} missing matcher"


def test_hooks_block_no_matcher_on_stop_and_subagent():
    block = setup_cmd.hooks_block()
    for ev in ("Stop", "SubagentStop"):
        assert "matcher" not in block[ev][0], f"{ev} must have no matcher"
        cmd = block[ev][0]["hooks"][0]["command"]
        assert cmd.endswith(f"hook {ev}"), f"{ev} command wrong: {cmd}"


# ── PostToolUseFailure ─────────────────────────────────────────────────────────

def test_failure_row_fields():
    def body(t):
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", tool_name="Bash",
            tool_use_id="tu1", error="Exit code 1", is_interrupt=False))
        evs = list(store.iter_events("s1"))
        assert len(evs) == 1
        ev = evs[0]
        assert ev["event"] == "PostToolUseFailure"
        assert ev["tool"] == "Bash"
        assert ev["tool_use_id"] == "tu1"
        assert ev["error"] is True
        assert "interrupted" not in ev
        assert "error_excerpt" in ev
    _with_tmp_store(body)


def test_failure_redacts_error_excerpt():
    def body(t):
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", tool_name="Bash",
            error=f"Exit code 1; token {SECRET}", is_interrupt=False))
        raw = (t / "sessions" / "s1" / "events.ndjson").read_text()
        assert SECRET not in raw, "secret reached disk"
        assert "<redacted>" in raw
        ev = json.loads(raw.splitlines()[0])
        assert len(ev["error_excerpt"]) <= 400
    _with_tmp_store(body)


def test_interrupt_row_flags():
    def body(t):
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", tool_name="Bash",
            tool_use_id="tu2", error="Interrupted by user", is_interrupt=True))
        ev = list(store.iter_events("s1"))[0]
        assert ev["interrupted"] is True
        assert ev["error"] is False
    _with_tmp_store(body)


def test_failure_vs_interrupt_distinct():
    """error=True ⊕ interrupted=True: they must not both appear on the same row."""
    def body(t):
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", error="oops", is_interrupt=False))
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", error="bye", is_interrupt=True))
        evs = list(store.iter_events("s1"))
        e_fail, e_int = evs[0], evs[1]
        assert e_fail["error"] is True and "interrupted" not in e_fail
        assert e_int["interrupted"] is True and e_int["error"] is False
    _with_tmp_store(body)


def test_failure_excerpt_cap():
    """error_excerpt must be ≤ 400 chars even for a very long error string."""
    def body(t):
        long_err = "x" * 2000
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", error=long_err, is_interrupt=False))
        ev = list(store.iter_events("s1"))[0]
        assert len(ev["error_excerpt"]) <= 400
    _with_tmp_store(body)


# ── PermissionDenied ───────────────────────────────────────────────────────────

def test_permission_denied_row_fields():
    def body(t):
        hook.handle("PermissionDenied", _payload(
            "PermissionDenied", tool_name="Bash",
            tool_use_id="tu3", reason="user denied the operation"))
        evs = list(store.iter_events("s1"))
        assert len(evs) == 1
        ev = evs[0]
        assert ev["event"] == "PermissionDenied"
        assert ev["tool"] == "Bash"
        assert ev["tool_use_id"] == "tu3"
        assert "reason" in ev
        assert len(ev["reason"]) <= 400
    _with_tmp_store(body)


def test_permission_denied_redacts_reason():
    def body(t):
        hook.handle("PermissionDenied", _payload(
            "PermissionDenied", tool_name="Bash",
            reason=f"user denied {SECRET}"))
        raw = (t / "sessions" / "s1" / "events.ndjson").read_text()
        assert SECRET not in raw
        assert "<redacted>" in raw
    _with_tmp_store(body)


def test_permission_denied_reason_cap():
    def body(t):
        hook.handle("PermissionDenied", _payload(
            "PermissionDenied", reason="r" * 2000))
        ev = list(store.iter_events("s1"))[0]
        assert len(ev["reason"]) <= 400
    _with_tmp_store(body)


# ── SubagentStop ───────────────────────────────────────────────────────────────

def test_subagent_stop_row_basic():
    def body(t):
        hook.handle("SubagentStop", _payload(
            "SubagentStop", agent_id="a1", agent_type="tester",
            stop_hook_active=False))
        evs = list(store.iter_events("s1"))
        assert len(evs) == 1
        ev = evs[0]
        assert ev["event"] == "SubagentStop"
        assert ev["agent_id"] == "a1"
        assert ev["agent_type"] == "tester"
        assert "cost_usd" not in ev
    _with_tmp_store(body)


def test_subagent_stop_cost_folding():
    def body(t):
        tr = t / "agent.jsonl"
        tr.write_text(json.dumps({"type": "assistant", "message": {
            "model": "claude-sonnet-4-6",
            "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}}) + "\n")
        hook.handle("SubagentStop", _payload(
            "SubagentStop", agent_id="a1", agent_type="tester",
            agent_transcript_path=str(tr), stop_hook_active=False))
        ev = list(store.iter_events("s1"))[0]
        totals = transcript.usage_from_transcript(str(tr))
        exp_cost, exp_tok, _ = transcript.estimate_cost(totals)
        assert ev.get("cost_usd") == exp_cost
        assert ev.get("tokens") == exp_tok
        assert ev.get("models") == ["claude-sonnet-4-6"]
    _with_tmp_store(body)


def test_subagent_stop_missing_transcript_skips_cost():
    def body(t):
        hook.handle("SubagentStop", _payload(
            "SubagentStop", agent_id="a1",
            agent_transcript_path="/no/such/file.jsonl",
            stop_hook_active=False))
        ev = list(store.iter_events("s1"))[0]
        assert "cost_usd" not in ev
    _with_tmp_store(body)


def test_subagent_stop_no_meta_written():
    """SubagentStop must not write meta.json (concurrent subagents would race)."""
    def body(t):
        hook.handle("SubagentStop", _payload(
            "SubagentStop", agent_id="a1", agent_type="tester",
            stop_hook_active=False))
        meta_path = t / "sessions" / "s1" / "meta.json"
        assert not meta_path.exists(), "SubagentStop must not write meta.json"
    _with_tmp_store(body)


# ── Agent attribution ──────────────────────────────────────────────────────────

def test_agent_id_present_when_in_payload():
    def body(t):
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", tool_name="Bash",
            agent_id="ag1", agent_type="explorer",
            error="err", is_interrupt=False))
        ev = list(store.iter_events("s1"))[0]
        assert ev.get("agent_id") == "ag1"
        assert ev.get("agent_type") == "explorer"
    _with_tmp_store(body)


def test_agent_id_absent_on_main_thread():
    def body(t):
        hook.handle("PreToolUse", _payload(
            "PreToolUse", tool_name="Bash",
            tool_use_id="tu0", tool_input={"command": "ls"}))
        ev = list(store.iter_events("s1"))[0]
        assert "agent_id" not in ev
        assert ev["tool_use_id"] == "tu0"
    _with_tmp_store(body)


def test_tool_use_id_on_pre():
    def body(t):
        hook.handle("PreToolUse", _payload(
            "PreToolUse", tool_name="Read",
            tool_use_id="xyz", tool_input={}))
        ev = list(store.iter_events("s1"))[0]
        assert ev["tool_use_id"] == "xyz"
    _with_tmp_store(body)


def test_tool_use_id_on_failure():
    def body(t):
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", tool_name="Bash",
            tool_use_id="tid", error="fail", is_interrupt=False))
        ev = list(store.iter_events("s1"))[0]
        assert ev["tool_use_id"] == "tid"
    _with_tmp_store(body)


def test_tool_use_id_on_denied():
    def body(t):
        hook.handle("PermissionDenied", _payload(
            "PermissionDenied", tool_name="Bash",
            tool_use_id="pdid", reason="no"))
        ev = list(store.iter_events("s1"))[0]
        assert ev["tool_use_id"] == "pdid"
    _with_tmp_store(body)


# ── Garbage payloads for new events ──────────────────────────────────────────

def test_garbage_payloads_return_zero():
    def body(t):
        for ev_name in ("PostToolUseFailure", "PermissionDenied", "SubagentStop"):
            for bad in ("not json {{{", "", '"just a string"', "[1,2]"):
                assert hook.handle(ev_name, io.StringIO(bad)) == 0
    _with_tmp_store(body)


def test_minimal_payloads_new_events():
    def body(t):
        for ev_name in ("PostToolUseFailure", "PermissionDenied", "SubagentStop"):
            assert hook.handle(ev_name, _payload(ev_name)) == 0
    _with_tmp_store(body)


def test_garbage_prints_nothing():
    def body(t):
        import contextlib
        import io as _io
        for ev_name in ("PostToolUseFailure", "PermissionDenied", "SubagentStop"):
            buf = _io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                hook.handle(ev_name, io.StringIO("not json {{{"))
            assert buf.getvalue() == "", f"{ev_name} printed output on garbage"
    _with_tmp_store(body)


# ── setup --write idempotent upgrade ──────────────────────────────────────────

def test_setup_write_adds_new_events_to_old_install():
    with tempfile.TemporaryDirectory() as t:
        sp = Path(t) / "s.json"
        old = {ev: [{"matcher": "*", "hooks": [{"type": "command",
               "command": f"llmsnitch hook {ev}"}]}]
               for ev in ("PreToolUse", "PostToolUse")}
        old["Stop"] = [{"hooks": [{"type": "command",
                                   "command": "llmsnitch hook Stop"}]}]
        sp.write_text(json.dumps({"hooks": old}))
        assert setup_cmd.run(True, io.StringIO(), settings_path=str(sp), env={},
                             snap_dir=str(Path(t) / "snaps")) == 0
        cfg = json.loads(sp.read_text())
        for ev in setup_cmd._EVENTS:
            assert ev in cfg["hooks"], ev


def test_setup_write_upgrade_idempotent():
    with tempfile.TemporaryDirectory() as t:
        sp = Path(t) / "s.json"
        old = {ev: [{"matcher": "*", "hooks": [{"type": "command",
               "command": f"llmsnitch hook {ev}"}]}]
               for ev in ("PreToolUse", "PostToolUse")}
        old["Stop"] = [{"hooks": [{"type": "command",
                                   "command": "llmsnitch hook Stop"}]}]
        sp.write_text(json.dumps({"hooks": old}))
        setup_cmd.run(True, io.StringIO(), settings_path=str(sp), env={},
                      snap_dir=str(Path(t) / "snaps"))
        cfg1 = json.loads(sp.read_text())
        setup_cmd.run(True, io.StringIO(), settings_path=str(sp), env={},
                      snap_dir=str(Path(t) / "snaps"))
        assert json.loads(sp.read_text()) == cfg1, "second upgrade run must be a no-op"


# ── hook_coverage ─────────────────────────────────────────────────────────────

def test_hook_coverage_missing_file():
    with tempfile.TemporaryDirectory() as t:
        assert gate.hook_coverage(str(Path(t) / "missing.json")) == []


def test_hook_coverage_invalid_json():
    with tempfile.TemporaryDirectory() as t:
        sp = Path(t) / "s.json"
        sp.write_text("{not json")
        assert gate.hook_coverage(str(sp)) == []


def test_hook_coverage_no_llmsnitch_wired():
    """No llmsnitch hook present at all → [] (stay silent; installed elsewhere)."""
    with tempfile.TemporaryDirectory() as t:
        sp = Path(t) / "s.json"
        sp.write_text(json.dumps({"hooks": {"PreToolUse": [
            {"hooks": [{"command": "other-tool"}]}]}}))
        assert gate.hook_coverage(str(sp)) == []


def test_hook_coverage_partial_old_install():
    with tempfile.TemporaryDirectory() as t:
        sp = Path(t) / "s.json"
        old = {ev: [{"matcher": "*", "hooks": [{"type": "command",
               "command": f"llmsnitch hook {ev}"}]}]
               for ev in ("PreToolUse", "PostToolUse")}
        old["Stop"] = [{"hooks": [{"type": "command",
                                   "command": "llmsnitch hook Stop"}]}]
        sp.write_text(json.dumps({"hooks": old}))
        missing = gate.hook_coverage(str(sp))
        assert sorted(missing) == sorted(
            ["PostToolUseFailure", "PermissionDenied", "SubagentStop"])


def test_hook_coverage_full_install():
    with tempfile.TemporaryDirectory() as t:
        sp = Path(t) / "s.json"
        sp.write_text(json.dumps({"hooks": setup_cmd.hooks_block()}))
        assert gate.hook_coverage(str(sp)) == []


# ── cmd_check coverage warning ────────────────────────────────────────────────

def test_cmd_check_warning_printed_on_partial_install():
    def body(t):
        store.append_event("sx", {"ts": 1.0, "event": "PostToolUse",
                                   "tool": "Read", "error": False})
        store.write_meta("sx", {"started_at": 1.0, "ended_at": 2.0})
        sp = Path(t) / "settings.json"
        old = {ev: [{"matcher": "*", "hooks": [{"type": "command",
               "command": f"llmsnitch hook {ev}"}]}]
               for ev in ("PreToolUse", "PostToolUse")}
        old["Stop"] = [{"hooks": [{"type": "command",
                                   "command": "llmsnitch hook Stop"}]}]
        sp.write_text(json.dumps({"hooks": old}))
        out = io.StringIO()
        rc = gate.cmd_check(dict(gate.DEFAULTS), out, settings_path=str(sp))
        assert "setup --write" in out.getvalue(), out.getvalue()
        assert rc == gate.EXIT_PASS   # exit code unchanged
    _with_tmp_store(body)


def test_cmd_check_no_warning_on_missing_settings():
    def body(t):
        store.append_event("sx", {"ts": 1.0, "event": "PostToolUse",
                                   "tool": "Read", "error": False})
        store.write_meta("sx", {"started_at": 1.0, "ended_at": 2.0})
        out = io.StringIO()
        rc = gate.cmd_check(dict(gate.DEFAULTS), out,
                            settings_path=str(Path(t) / "missing.json"))
        assert "setup --write" not in out.getvalue()
        assert rc == gate.EXIT_PASS
    _with_tmp_store(body)


def test_cmd_check_no_warning_on_full_install():
    def body(t):
        store.append_event("sx", {"ts": 1.0, "event": "PostToolUse",
                                   "tool": "Read", "error": False})
        store.write_meta("sx", {"started_at": 1.0, "ended_at": 2.0})
        sp = Path(t) / "settings.json"
        sp.write_text(json.dumps({"hooks": setup_cmd.hooks_block()}))
        out = io.StringIO()
        rc = gate.cmd_check(dict(gate.DEFAULTS), out, settings_path=str(sp))
        assert "setup --write" not in out.getvalue()
        assert rc == gate.EXIT_PASS
    _with_tmp_store(body)


def test_cmd_check_coverage_does_not_change_exit_code():
    """Coverage warning is informational — exit code must stay the same."""
    def body(t):
        store.append_event("sx", {"ts": 1.0, "event": "PostToolUse",
                                   "tool": "Read", "error": False})
        store.write_meta("sx", {"started_at": 1.0, "ended_at": 2.0})
        # With partial hooks
        sp_old = Path(t) / "old.json"
        old = {"Stop": [{"hooks": [{"type": "command",
                                    "command": "llmsnitch hook Stop"}]}]}
        sp_old.write_text(json.dumps({"hooks": old}))
        out_old = io.StringIO()
        rc_old = gate.cmd_check(dict(gate.DEFAULTS), out_old,
                                settings_path=str(sp_old))
        # Without any settings file
        out_none = io.StringIO()
        rc_none = gate.cmd_check(dict(gate.DEFAULTS), out_none,
                                 settings_path=str(Path(t) / "missing.json"))
        assert rc_old == rc_none, f"exit codes differ: {rc_old} vs {rc_none}"
    _with_tmp_store(body)


if __name__ == "__main__":
    from tests._seams import run
    sys.exit(run(globals()))
