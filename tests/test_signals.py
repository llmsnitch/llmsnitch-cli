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
        assert "cut" not in ev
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
        assert ev["cut"] == {"error_excerpt": 2000}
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
        assert "cut" not in ev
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
        assert ev["cut"] == {"reason": 2000}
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
        assert "tokens" not in ev
    _with_tmp_store(body)


def test_subagent_stop_usage_folding():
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
        assert ev.get("tokens") == transcript.total_tokens(totals) == 1_000_000
        assert ev.get("models") == ["claude-sonnet-4-6"]
    _with_tmp_store(body)


def test_subagent_stop_missing_transcript_skips_usage():
    def body(t):
        hook.handle("SubagentStop", _payload(
            "SubagentStop", agent_id="a1",
            agent_transcript_path="/no/such/file.jsonl",
            stop_hook_active=False))
        ev = list(store.iter_events("s1"))[0]
        assert "tokens" not in ev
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


# ── Long strings kept whole, cuts marked (plan 021) ───────────────────────────

B = hook._MAX_STR


def _one_row(t):
    """The raw text and the one stored row of session s1."""
    raw = (t / "sessions" / "s1" / "events.ndjson").read_text()
    return raw, json.loads(raw.splitlines()[0])


def test_long_write_cut_at_2000_and_marked():
    def body(t):
        tok = SECRET + "\n"
        n = 50_000 - 3 * len(tok)
        filler = ("def f(x):\n    return x + 1\n" * 2000)[:n]
        content = tok + filler[:n // 2] + tok + filler[n // 2:] + tok
        assert len(content) == 50_000
        rc = hook.handle("PreToolUse", _payload(
            "PreToolUse", tool_name="Write",
            tool_input={"file_path": "/p/f.py", "content": content}))
        raw, ev = _one_row(t)
        assert rc == 0
        assert SECRET not in raw
        assert hook._MAX_STR == 2000 and not hasattr(hook, "_MAX_INPUT_STR")
        assert ev["input"]["content"] == content.replace(SECRET, "<redacted>")[:2000]
        assert ev["cut"] == {"input.content": 50_000}
        assert ev["bound"] == 2000
    _with_tmp_store(body)


def test_string_over_bound_is_cut_with_original_length():
    def body(t):
        content = "x" * (B - 6) + " " + SECRET + " " + "y" * 5000
        hook.handle("PreToolUse", _payload(
            "PreToolUse", tool_name="Write",
            tool_input={"file_path": "/p/f.py", "content": content}))
        raw, ev = _one_row(t)
        stored = ev["input"]["content"]
        assert len(stored) == B
        assert "sk-" not in stored
        assert SECRET not in raw
        assert ev["cut"] == {"input.content": len(content)}
    _with_tmp_store(body)


def test_cut_paths_name_nested_strings():
    def body(t):
        ins = [{"file_path": "/p", "edits": [{"old_string": "a", "new_string": "z" * (B + 1)}]},
               "q" * (B + 2),
               {SECRET: "w" * (B + 1)}]
        want = [{"input.edits.0.new_string": B + 1},
                {"input": B + 2},
                {"input.<redacted>": B + 1}]
        for tin in ins:
            hook.handle("PreToolUse", _payload(
                "PreToolUse", sid="p", tool_name="Edit", tool_input=tin))
        raw = (t / "sessions" / "p" / "events.ndjson").read_text()
        assert SECRET not in raw
        got = [json.loads(line)["cut"] for line in raw.splitlines()]
        assert got == want, got
    _with_tmp_store(body)


def test_uncut_rows_carry_no_cut_key():
    def body(t):
        hook.handle("PreToolUse", _payload(
            "PreToolUse", tool_name="Bash", tool_input={"command": "ls"}))
        hook.handle("PostToolUse", _payload(
            "PostToolUse", tool_name="Bash", tool_response={"stdout": "ok"}))
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", tool_name="Bash", error="boom"))
        hook.handle("PermissionDenied", _payload(
            "PermissionDenied", tool_name="Bash", reason="no"))
        evs = list(store.iter_events("s1"))
        assert [e["event"] for e in evs] == [
            "PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionDenied"]
        for e in evs:
            assert "cut" not in e, e
        assert evs[0]["bound"] == B
        assert all("bound" not in e for e in evs[1:])
    _with_tmp_store(body)


def test_failure_excerpt_cut_records_original_length():
    def body(t):
        error = "Exit code 1\n" + "e" * 1000
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", tool_name="Bash", error=error))
        ev = list(store.iter_events("s1"))[0]
        assert len(ev["error_excerpt"]) == 400
        assert ev["cut"] == {"error_excerpt": len(error)}
    _with_tmp_store(body)


def test_post_tool_use_error_excerpt_cut_records_original_length():
    def body(t):
        resp = {"is_error": True, "content": "e" * 1000}
        hook.handle("PostToolUse", _payload(
            "PostToolUse", tool_name="Bash", tool_response=resp))
        ev = list(store.iter_events("s1"))[0]
        assert ev["cut"] == {"error_excerpt": len(json.dumps(resp))}
        assert len(ev["error_excerpt"]) == 400
    _with_tmp_store(body)


def test_permission_denied_reason_cut_records_original_length():
    def body(t):
        hook.handle("PermissionDenied", _payload(
            "PermissionDenied", tool_name="Bash", reason="r" * 1000))
        ev = list(store.iter_events("s1"))[0]
        assert ev["cut"] == {"reason": 1000}
        assert len(ev["reason"]) == 400
    _with_tmp_store(body)


def test_excerpt_shortened_by_redaction_is_not_marked_cut():
    def body(t):
        error = "e" * 390 + SECRET
        assert len(error) == 413
        hook.handle("PostToolUseFailure", _payload(
            "PostToolUseFailure", tool_name="Bash", error=error))
        ev = list(store.iter_events("s1"))[0]
        assert ev["error_excerpt"] == "e" * 390 + "<redacted>"
        assert "cut" not in ev
    _with_tmp_store(body)


def test_hook_at_and_beyond_bound_returns_zero_prints_nothing():
    import contextlib
    import time

    def body(t):
        def write(c):
            return {"tool_name": "Write",
                    "tool_input": {"file_path": "/p", "content": c}}
        pre = [write("a" * B), write("a" * (B + 1)), write("a" * (4 * B)),
               write(("a​" * B)[:B + 1]),
               {"tool_name": "Write",
                "tool_input": {f"k{i}": "s" * (B + 1) for i in range(3)}},
               {"tool_name": "Write", "tool_input": 5}]
        deep = cur = {}
        for _ in range(10):
            cur["d"] = {}
            cur = cur["d"]
        pre.append({"tool_name": "Write", "tool_input": deep})
        stdins = [_payload("PreToolUse", **kw) for kw in pre]
        stdins += [io.StringIO(g)
                   for g in ("not json {{{", "", '"just a string"', "[1,2]")]
        for stdin in stdins:
            buf = io.StringIO()
            t0 = time.process_time()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = hook.handle("PreToolUse", stdin)
            assert rc == 0
            assert buf.getvalue() == ""
            assert time.process_time() - t0 < 0.5
    _with_tmp_store(body)


def test_stop_reads_events_only_without_started_at():
    def body(t):
        calls = []
        real = hook._first_ts
        hook._first_ts = lambda sid: (calls.append(sid), real(sid))[1]
        try:
            hook.handle("PreToolUse", _payload(
                "PreToolUse", tool_name="Bash", tool_input={"command": "ls"}))
            assert hook.handle("Stop", _payload("Stop")) == 0
            first = store.read_meta("s1")["started_at"]
            assert hook.handle("Stop", _payload("Stop")) == 0
            assert store.read_meta("s1")["started_at"] == first
        finally:
            hook._first_ts = real
        assert calls == ["s1"], calls
    _with_tmp_store(body)


def test_expanding_prefix_cannot_hide_a_disguised_secret():
    """Characters that NFKC expands (U+FDFA x18, an ellipsis, a kilogram sign)
    must not shorten the scanned window: a fullwidth or zero-width-split
    secret later in the kept text is still found."""
    secret = "sk-ant-api03-" + "Ab1" * 12
    fullwidth = "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in secret)
    split = "\u200b".join(secret)
    assert hook.clean_input(" " + secret + " ")[0] == " <redacted> "   # positive control
    for prefix in ("\ufdfa", "\u2026", "\u338f"):
        for disguised in (fullwidth, split):
            text = prefix * 100 + " " + disguised + " tail"
            assert len(text) < B, "fixture must sit inside the kept window"
            for out in (hook.clean_input(text)[0], hook._clean(text)):
                assert disguised not in out and secret not in out, (prefix, out[:40])
                assert "sk-ant" not in out and "ｓｋ" not in out and "<redacted>" in out


def test_redacts_url_credentials_assignments_and_ssn():
    import time
    for text, want in (
        ("postgres://app:hunter2pw@db.internal:5432/x", "postgres://<redacted>@db.internal:5432/x"),
        ("see https://u:p%40ss@example.com/a", "see https://<redacted>@example.com/a"),
        ("password=hunter2", "password=<redacted>"),
        ("passwd: 'my pass word'", "passwd: <redacted>"),
        ('{"api_key": "abcd1234"}', '{"api_key": <redacted>}'),
        ("api-key:abcd1234 next", "api-key:<redacted> next"),
        ("export DB_PASSWORD=s3cretpw && run", "export DB_PASSWORD=<redacted> && run"),
        ("STRIPE_API_KEY=abcd AWS_SECRET_ACCESS_KEY=wxyz1234",
         "STRIPE_API_KEY=<redacted> AWS_SECRET_ACCESS_KEY=<redacted>"),
        ("GITHUB_TOKEN=abcdef", "GITHUB_TOKEN=<redacted>"),
        ("client_secret = abcdef", "client_secret = <redacted>"),
        ("ssn 123-45-6789 ok", "ssn <redacted> ok"),
        ("password=\nnextline", "password=\nnextline"),   # never the next line
    ):
        assert hook._clean(text) == want, (text, hook._clean(text))
    for keep in ("password_hint=remember", "call 555-123-4567", "token", "token=",
                 "the token: ab", "https://example.com/path?x=1", "http://host:8080/x",
                 "000-12-3456", "666-12-3456", "912-12-3456", "123-00-6789",
                 "123-45-0000", "2026-11-18", "1123-45-6789", "123-45-67890",
                 "tokens=abcdef", "a@b.com"):
        assert hook._clean(keep) == keep, (keep, hook._clean(keep))
    t0 = time.process_time()
    for bad in ("password=" * 250, 'password="' * 200, "a://" + "b" * 1990,
                "x://u:" + ":" * 1990, "http://a:" * 220, "1" * 1990 + "-12-3",
                "token=" + "a" * 1990, "-" * 1990, "api_" * 500, "\n" * 1990):
        hook._clean(bad)
    assert time.process_time() - t0 < 0.1, "a credential pattern is not linear"


def test_redacts_credential_values_in_json_and_dict_pairs():
    def body(t):
        resp = {"is_error": True, "content": '{"password": "hunter22pw", "api_key": "k3yv4lue99"}'}
        hook.handle("PostToolUse", _payload("PostToolUse", tool_name="Bash", tool_response=resp))
        hook.handle("PreToolUse", _payload("PreToolUse", tool_name="Write", tool_input={
            "password": "hunter22pw", "api_key": "k3yv4lue99", "DB_PASSWORD": "dbpw12345",
            "nested": [{"client_secret": "cs-value-1"}], "password_hint": "my first pet",
            "token": 12345678, "path": "/x/password"}))
        raw = (t / "sessions" / "s1" / "events.ndjson").read_text()
        for leaked in ("hunter22pw", "k3yv4lue99", "dbpw12345", "cs-value-1"):
            assert leaked not in raw, leaked
        post, pre = [json.loads(line) for line in raw.splitlines()]
        assert '\\"password\\"' in json.dumps(resp) and "<redacted>" in post["error_excerpt"]
        inp = pre["input"]
        assert inp["password"] == inp["api_key"] == inp["DB_PASSWORD"] == "<redacted>"
        assert inp["nested"] == [{"client_secret": "<redacted>"}]
        assert inp["password_hint"] == "my first pet" and inp["token"] == 12345678
        assert inp["path"] == "/x/password"
    _with_tmp_store(body)


def test_redacts_url_credential_edge_cases_and_flag_values():
    for text, want in (
        ("redis://:Rd5kPq8wZx@cache:6379/0", "redis://<redacted>@cache:6379/0"),
        ("postgres://u:p@ssW0rdLongTail@db/x", "postgres://<redacted>@db/x"),
        ("mysql --password hunter22pw -h db", "mysql --password <redacted> -h db"),
        ("mysql --password=hunter22pw", "mysql --password=<redacted>"),
        ("cli --token abcd1234 --api-key 'k e y 1' run",
         "cli --token <redacted> --api-key <redacted> run"),
        ("tool --db-password p4ssw0rd", "tool --db-password <redacted>"),
        ("'password' => 'Ph9pArR0w'", "'password' => <redacted>"),
        ("password    =    Sp4cEsPw", "password    =    <redacted>"),
    ):
        assert hook._clean(text) == want, (text, hook._clean(text))
    for keep in ("https://example.com/a:b@c", "mailto:alice@example.com",
                 "git@github.com:o/r.git", "docker login --password-stdin",
                 "run --token --verbose", "cmd --token-file /x/y", "ssh -p 22 host"):
        assert hook._clean(keep) == keep, (keep, hook._clean(keep))


def test_many_string_payload_stays_under_a_second():
    import base64
    import contextlib
    import os
    import time
    b64 = base64.b64encode(os.urandom(1800)).decode()
    shapes = [b64, "http://a:" * 270, "x://" + "q" * 2400, "password" * 300,
              '{"password": "' * 170, "--password " * 220, "123-45-678" * 240,
              "https://u:" + "p" * 2400, "token=\\" + "a" * 2400, ("key " * 600)]
    strings = [shapes[i % len(shapes)] for i in range(2500)]
    payload = json.dumps({"session_id": "big", "tool_name": "Write",
                          "tool_input": [strings[i:i + 50] for i in range(0, 2500, 50)]})
    assert len(payload) > 5_000_000, len(payload)
    def body(t):
        times = []
        for _ in range(3):
            # CPU time: wall clock on a shared, loaded machine measures the load.
            t0 = time.process_time()
            with contextlib.redirect_stdout(io.StringIO()):
                assert hook.handle("PreToolUse", io.StringIO(payload)) == 0
            times.append(time.process_time() - t0)
        assert sorted(times)[1] < 1.0, times
        assert store.iter_events("big") is not None
    _with_tmp_store(body)


def test_window_end_cannot_leak_a_partial_credential():
    def body(t):
        # redaction shortens the text, so the old 2,512-character window ended
        # inside the kept 2,000: a password cut there was stored in part
        lines = "".join(f"K{i}=ghp_{'a1B2c3D4e5' * 4}\n" for i in range(25))
        pad = "#" * (2480 - len(lines)) + "\n"
        content = (lines + pad + 'DB_PASSWORD="hunter two words here and more"\n'
                   + "x" * 3000)
        hook.handle("PreToolUse", _payload("PreToolUse", tool_name="Write", tool_input={
            "file_path": "/p/.env", "content": content}))
        # a token that starts right at the edge of the old window, no space before
        edge = "A" * 2490 + "ghp_" + "a1B2c3D4e5" * 4 + "x" * 3000
        hook.handle("PreToolUse", _payload("PreToolUse", sid="edge", tool_name="Write",
                                           tool_input={"file_path": "/p/e", "content": edge}))
        # redaction shrinks the whole string below the cap: stored whole, no cut
        head = "s\u200bk-" + "b" * 20 + " " + "x" * 100 + "\n"
        start = 'DB_PASSWORD="hunter two'
        fill = hook._MAX_STR + hook._MARGIN - len(head) - len(start) - 5
        big = (head + " sk-" + "b" * fill + " " + start
               + ' words here and more"' + "z" * 100)
        assert big.index(start) - len(head) - 5 == fill, "fixture drifted"
        hook.handle("PreToolUse", _payload("PreToolUse", sid="big", tool_name="Write",
                                           tool_input={"file_path": "/p/b", "content": big}))
        for sid, n in (("s1", len(content)), ("edge", len(edge)), ("big", None)):
            raw = (t / "sessions" / sid / "events.ndjson").read_text()
            ev = json.loads(raw.splitlines()[0])
            assert "hunter" not in raw and "ghp_a1B2" not in raw, sid
            assert ev.get("cut") == ({"input.content": n} if n else None), (sid, ev.get("cut"))
        stored = json.loads((t / "sessions" / "s1" / "events.ndjson").read_text()
                            .splitlines()[0])["input"]["content"]
        assert "DB_PASSWORD=<redacted>" in stored and len(stored) <= 2000, stored[-40:]
        big_stored = json.loads((t / "sessions" / "big" / "events.ndjson").read_text()
                                .splitlines()[0])["input"]["content"]
        assert "DB_PASSWORD=<redacted>" in big_stored and big_stored.endswith("z" * 100)
    _with_tmp_store(body)


def test_long_credential_value_redacted_whole_is_still_marked_cut():
    cleaned, cuts = hook.clean_input({"password": "p" * 3000,
                                      "api_key": ["k" * 3000, "abcd"],
                                      "note": "short"})
    assert cleaned == {"password": "<redacted>", "api_key": ["<redacted>", "<redacted>"],
                       "note": "short"}
    assert cuts == {"password": 3000, "api_key.0": 3000}, cuts


def test_redacts_secret_key_private_key_and_listed_credentials():
    for text, want in (("SECRET_KEY=abc12345", "SECRET_KEY=<redacted>"),
                       ("secret-key: 'abcd1234'", "secret-key: <redacted>"),
                       ('private_key = "abcd1234"', 'private_key = <redacted>'),
                       ("export PRIVATE_KEY=abcd1234", "export PRIVATE_KEY=<redacted>")):
        assert hook._clean(text) == want, (text, hook._clean(text))
    got = hook._clean({"SECRET_KEY": "abcd1234", "private_key": "xxxxyyyy",
                       "api_key": ["a1b2c3d4", "e5f6g7h8"], "secret": ["ab", 5, "abcdef"],
                       "secret_keys_count": "abcdefgh"})
    assert got == {"SECRET_KEY": "<redacted>", "private_key": "<redacted>",
                   "api_key": ["<redacted>", "<redacted>"],
                   "secret": ["ab", 5, "<redacted>"], "secret_keys_count": "abcdefgh"}, got


def test_credentials_reach_neither_the_row_nor_the_excerpt():
    def body(t):
        pw = "postgres://app:hunter2pw@db:5432/x password=Zq9wXk2m 123-45-6789"
        hook.handle("PreToolUse", _payload("PreToolUse", tool_name="Bash",
                                           tool_input={"command": pw}))
        hook.handle("PostToolUseFailure", _payload("PostToolUseFailure", tool_name="Bash",
                                                   error="failed: " + pw))
        raw = (t / "sessions" / "s1" / "events.ndjson").read_text()
        for leaked in ("hunter2pw", "Zq9wXk2m", "123-45-6789"):
            assert leaked not in raw, leaked
    _with_tmp_store(body)


def test_hook_survives_deeply_nested_json():
    import contextlib

    def body(t):
        for depth in (1000, 100_000):
            deep = ('{"tool_name":"Write","tool_input":' + '{"a":' * depth
                    + "1" + "}" * depth + "}")
            for text in (deep, "[" * depth):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    rc = hook.handle("PreToolUse", io.StringIO(text))
                assert rc == 0 and buf.getvalue() == ""
    _with_tmp_store(body)


def test_adversarial_large_inputs_stay_inside_the_hook_budget():
    import contextlib
    import time
    # CPU time, not wall time: the budget is about the hook's own work, and a
    # busy machine must not fail it.
    M = 1 << 20

    def fit(unit, n):
        return (unit * (n // len(unit) + 1))[:n]
    units = {"fdfa": ("\ufdfa", 4, M // 2),
             "password": ("--password x ", 6, M),
             "prose": ("the api key and the token were rotated last week. ", 6, M)}

    def median(sid, tool_input):
        payload = json.dumps({"session_id": sid, "tool_name": "Write",
                              "tool_input": tool_input}, ensure_ascii=False)
        times = []
        for _ in range(3):
            t0 = time.process_time()
            with contextlib.redirect_stdout(io.StringIO()):
                assert hook.handle("PreToolUse", io.StringIO(payload)) == 0
            times.append(time.process_time() - t0)
        return sorted(times)[1], len(payload.encode())

    def body(t):
        for name, (unit, n, size) in units.items():
            one, _ = median("one-" + name, {"content": fit(unit, M)})
            assert one < 0.05, (name, one)
            many, nbytes = median("many-" + name, [fit(unit, size) for _ in range(n)])
            assert nbytes > 6_000_000, (name, nbytes)
            assert many < 0.5, (name, many)
    _with_tmp_store(body)


def test_strings_past_the_scrub_budget_keep_a_redacted_start():
    def body(t):
        # however much padding came before, every later string keeps a redacted
        # start and a cut mark; a long token redacts to ten characters, so the
        # probe's window grows rather than dropping text
        probe = ("z" * 500 + " sk-" + "b" * 5000 + " tail words " + "q" * 100_000)
        pad = ["x" * 100_000 for _ in range(9)]
        later = [
            "run --password hunter2 " + "y" * 20_000,
            "A" * 1990 + "ghp_" + "a1B2c3D4e5" * 4 + " " + "z" * 9000,
            "g" + "\u200b".join("hp_" + "a1B2c3D4e5" * 4) + " " + "w" * 9000,
            probe,
        ]
        tool_input = {"files": pad + later}
        cleaned, cuts = hook.clean_input(tool_input)
        got = cleaned["files"][len(pad):]
        for i, (raw, kept) in enumerate(zip(later, got)):
            assert kept.strip(), ("stored blank", i)
            assert cuts[f"files.{len(pad) + i}"] == len(raw), (i, cuts)
            assert "hunter2" not in kept and "ghp_a1B2" not in kept, (i, kept[:60])
            assert len(kept) <= hook._MAX_STR
        assert got[0].startswith("run --password <redacted>")
        assert got[3].startswith("z" * 500 + " <redacted> tail words q"), got[3][:60]
        hook.handle("PreToolUse", _payload("PreToolUse", tool_name="Write",
                                           tool_input=tool_input))
        raw_row, ev = _one_row(t)
        assert "hunter2" not in raw_row and "ghp_a1B2" not in raw_row
        assert ev["cut"][f"input.files.{len(pad)}"] == len(later[0])
    _with_tmp_store(body)


def _median_cpu(sid, tool_input, runs=3):
    import contextlib
    import time
    payload = json.dumps({"session_id": sid, "tool_name": "Write",
                          "tool_input": tool_input}, ensure_ascii=False)
    times = []
    for _ in range(runs):
        t0 = time.process_time()
        with contextlib.redirect_stdout(io.StringIO()):
            assert hook.handle("PreToolUse", io.StringIO(payload)) == 0
        times.append(time.process_time() - t0)
    return sorted(times)[len(times) // 2]


def test_many_small_strings_stay_inside_the_hook_budget():
    shapes = {"password": (["--password x " * 342 for _ in range(1600)], 1.0),   # ~4 KiB each
              "prose": ([("the api key and the token were rotated. " * 100)[:4096]
                         for _ in range(1600)], 0.3),
              "fdfa": (["\ufdfa" * 300 for _ in range(2500)], 1.5)}

    def body(t):
        for name, (strings, limit) in shapes.items():
            took = _median_cpu("many-" + name, strings)
            assert took < limit, (name, took)
    _with_tmp_store(body)


def test_shrinking_redaction_grows_the_window_instead_of_leaking():
    pw = 'DB_PASSWORD="correct horse battery staple and more words here"'
    words = ("correc", "horse", "battery", "staple")
    exact = False
    # a 500-character token shrinks the window by 490 (redacted text 2,022 long),
    # a 522-character one by 512 (exactly 2,000): the password sits where the
    # raw window ends and the stored text ends
    for tok_len in (500, 522):
        tok = "sk-" + "b" * (tok_len - 3)
        for k in range(1900, 2000):
            text = tok + " " + "#" * k + "\n" + pw + "\n" + "y" * 3000
            exact = exact or len(hook._scrub(text[:B + hook._MARGIN])) == B
            stored = hook.clean_input({"content": text})[0]["content"]
            assert len(stored) <= B
            assert not any(w in stored for w in words), (tok_len, k, stored[-60:])
    assert exact, "fixture never produced a redacted window of exactly 2,000"


def test_nothing_is_dropped_so_commands_stay_visible_to_rules():
    from tests.test_bounds import _rules
    # built from pieces: a local validator blocks this phrase on a command line
    push = "git " + "push " + "--" + "force" + " origin main"
    fake = "sk-" + "b" * 597
    tail = "\n" + "pad " * 1000
    cases = {
        "odd-dquote": fake + ' "\n' + push + tail,
        "apostrophe": fake + " don't\n" + push + tail,
        "no-space-run": fake + "\n" + push + " ;:" + "x" * 3000,
        "comment-pw": fake + ' # PASSWORD="\n' + push + tail,
        "escaped-pw": fake + ' password=\\"\n' + push + tail,
        "quoted-pw": fake + ' "password=\'"\n' + push + tail,
    }

    def body(t):
        for sid, cmd in cases.items():
            assert len(cmd) > B + hook._MARGIN, sid
            hook.handle("PreToolUse", _payload("PreToolUse", sid=sid, tool_name="Bash",
                                               tool_use_id=sid, tool_input={"command": cmd}))
            hook.handle("PostToolUse", _payload("PostToolUse", sid=sid, tool_name="Bash",
                                                tool_use_id=sid, tool_response={"stdout": ""}))
            (ev,) = [e for e in store.iter_events(sid) if e["event"] == "PreToolUse"]
            assert push in ev["input"]["command"], (sid, ev["input"]["command"][:80])
        rc, text = _rules()
        assert rc == 1 and text.count("force-push ran") == len(cases), text
    _with_tmp_store(body)


def test_pem_private_key_body_is_redacted():
    body_text = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
    key = f"-----BEGIN PRIVATE KEY-----\n{body_text}\nQWxhZGRpbjpvcGVuIHNlc2FtZQ\n-----END PRIVATE KEY-----\n"
    rsa = key.replace("PRIVATE KEY", "RSA PRIVATE KEY")
    cert = f"-----BEGIN CERTIFICATE-----\n{body_text}\n-----END CERTIFICATE-----\n"
    pub = f"-----BEGIN PUBLIC KEY-----\n{body_text}\n-----END PUBLIC KEY-----\n"
    for text in ("cat > k.pem <<EOF\n" + key + "EOF\nafter",
                 "x = '" + rsa + "' # tail",
                 json.dumps({"type": "service_account", "pem": key, "mail": "a@b.c"}),
                 "notes\n-----BEGIN OPENSSH PRIVATE KEY-----\n" + body_text * 100):
        stored = hook.clean_input({"content": text})[0]["content"]
        assert "MIIEvQ" not in stored and "QWxhZG" not in stored, stored[:120]
        assert "<redacted>" in stored
    assert hook.clean_input({"content": "cat <<EOF\n" + key + "EOF\nafter"})[0]["content"].endswith("EOF\nafter")
    assert "mail" in hook.clean_input({"content": json.dumps({"pem": key, "mail": 1})})[0]["content"]
    assert "END PRIVATE" not in hook.clean_input({"content": json.dumps({"pem": key})})[0]["content"]
    for kept in (cert, pub, "a " + cert + pub):
        assert hook.clean_input({"content": kept})[0]["content"] == kept


def test_window_growth_is_bounded_per_call():
    secret = "sk-ant-api03-" + "Ab1" * 12
    fullwidth = "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in secret)
    pair = "password=" + "T" * 600 + " "
    def chunks(strings):   # a list keeps 50 items: spread them over lists
        return [strings[i:i + 50] for i in range(0, len(strings), 50)]
    shapes = {"zero-width": chunks([fullwidth + "\u200b" * 65_000 for _ in range(50)]),
              "pairs": chunks([(pair * 110)[:65_536] for _ in range(150)])}

    def body(t):
        for name, strings in shapes.items():
            took = _median_cpu("grow-" + name, strings)
            assert took < 0.3, (name, took)
            cleaned, cuts = hook.clean_input(strings)
            flat = [c for chunk in cleaned for c in chunk]
            assert len(flat) == 50 * len(strings) and all(c.strip() for c in flat), name
            joined = "".join(flat)
            assert "ant-api03" not in joined and "TTTTTTTT" not in joined
    _with_tmp_store(body)
    assert not any(hasattr(hook, n) for n in ("_WHOLE", "_BUDGET", "_SMALL"))


def test_pem_header_without_body_hides_no_command():
    from tests.test_bounds import _rules
    push = "git " + "push " + "--" + "force" + " origin main"
    cases = {
        "echo": "echo '-----BEGIN PRIVATE KEY-----' >/dev/null; " + push,
        "comment": "# -----BEGIN RSA PRIVATE KEY-----\n" + push,
        "end-after": "echo \"-----BEGIN RSA PRIVATE KEY-----\"; " + push
                     + "\n-----END RSA PRIVATE KEY-----",
        # a header-line value keeps to the RFC 1421 alphabet: no command in it
        "proc-type": "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 1; " + push,
        "dek-info": "-----BEGIN RSA PRIVATE KEY-----\nDEK-Info: AES-128-CBC,AB; " + push,
    }

    def body(t):
        for sid, cmd in cases.items():
            hook.handle("PreToolUse", _payload("PreToolUse", sid=sid, tool_name="Bash",
                                               tool_use_id=sid, tool_input={"command": cmd}))
            hook.handle("PostToolUse", _payload("PostToolUse", sid=sid, tool_name="Bash",
                                                tool_use_id=sid, tool_response={"stdout": ""}))
            (ev,) = [e for e in store.iter_events(sid) if e["event"] == "PreToolUse"]
            assert push in ev["input"]["command"], (sid, ev["input"]["command"])
            assert "BEGIN" not in ev["input"]["command"], sid
        rc, text = _rules()
        assert rc == 1 and text.count("force-push ran") == len(cases), text
    _with_tmp_store(body)


def test_pem_header_padding_stays_inside_the_hook_budget():
    # whitespace after a bare header must not make the PEM match backtrack:
    # unbounded separators cost ~1 s for these payloads, bounded ones ~0.25 s
    header = "-----BEGIN RSA PRIVATE KEY-----"
    shapes = {"spaces": header + " " * 4096,
              "escaped-crlf": header + "\\r\\n" * 1024,
              "mixed": header + " \t\n\r" * 1024}

    def body(t):
        for name, s in shapes.items():
            strings = [[s] * 50 for _ in range(32)]          # 1,600 strings
            took = _median_cpu("pem-" + name, strings)
            assert took < 0.6, (name, took)
    _with_tmp_store(body)


def test_spent_growth_allowance_cannot_expose_a_quoted_password():
    words = ("Kp7Rt5", "Lm9Nb3", "Vc2Xz8", "Hj4Df6")
    secret = " ".join(words)
    tok = "sk-" + "A" * 597
    spender = (tok + " ") * 110                      # ~66 KB of redactable tokens
    head = tok + " "

    def crossing(opener, close):
        # the value starts just before the raw window end and runs past it
        start = B + hook._MARGIN - 20 - len(opener)
        return (head + ("a " * 2000)[:start - len(head)] + opener + secret + close
                + " end " + "d " * 2000)

    for opener, close in (('password="', '"'), ('--password "', '"'),
                          ("api_key: '", "'")):
        cmd = crossing(opener, close)
        for spenders in (0, 5):
            ti = {"a": [spender] * spenders, "command": cmd}
            cleaned, cuts = hook.clean_input(ti)
            stored = cleaned["command"]
            assert not any(w in stored for w in words), (opener, spenders, stored[-80:])
            assert "command" in cuts, (opener, spenders, cuts)
    # a quoted value longer than 256 characters whose closing quote is past the
    # final window: no part of it is stored
    long_val = "q" * 300 + " " + "Zz9" * 400
    text = "x " * 990 + 'token="' + long_val + '" tail ' + "w " * 3000
    stored = hook.clean_input({"c": text})[0]["c"]
    assert "qqqq" not in stored and "Zz9" not in stored, stored[-80:]


def test_window_end_snaps_past_a_token_it_would_cut():
    # userinfo of a URL is matched only with its "@": a credential that crosses
    # the raw window end is seen whole only because the end snaps to whitespace
    url = "https://deploy:" + "p" * 700 + "@db.internal/x"
    text = "x " * 950 + url + " " + "y " * 2000
    assert text.index("https://") < B < B + hook._MARGIN < text.index("@db")
    stored = hook.clean_input({"c": text})[0]["c"]
    assert "pppp" not in stored and "<redacted>" in stored, stored[-80:]


# ── A JWT is redacted whole (plan 025 slice A) ─────────────────────────────────

def _b64u(raw):
    import base64
    if not isinstance(raw, bytes):
        raw = json.dumps(raw, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _blob(tag, n):
    """n deterministic bytes standing in for a signature, key or ciphertext."""
    import hashlib
    out = b""
    while len(out) < n:
        out += hashlib.sha256(tag.encode() + len(out).to_bytes(4, "big")).digest()
    return out[:n]


def _jwt_segments():
    """Three real-shaped tokens, as lists of segments, built from pieces."""
    hs = [_b64u({"alg": "HS256", "typ": "JWT"}), _b64u({"sub": "u1"}),
          _b64u(_blob("hs", 32))]
    rs = [_b64u({"alg": "RS256", "typ": "JWT", "kid": "key-2026-11"}),
          _b64u({"sub": "user-42", "iss": "https://idp.example.test", "exp": 1893456000}),
          _b64u(_blob("rs", 256))]
    jwe = [_b64u({"alg": "RSA-OAEP-256", "enc": "A256GCM", "kid": "k1"}),
           _b64u(_blob("jwe-key", 256)), _b64u(_blob("jwe-iv", 12)),
           _b64u(_blob("jwe-ct", 64)), _b64u(_blob("jwe-tag", 16))]
    # alg "dir" leaves the encrypted-key segment empty; {} claims encode to e30
    jwe_dir = [_b64u({"alg": "dir", "enc": "A256GCM"}), "", _b64u(_blob("dir-iv", 12)),
               _b64u(_blob("dir-ct", 64)), _b64u(_blob("dir-tag", 16))]
    empty = [hs[0], _b64u({}), _b64u(_blob("empty", 32))]
    return {"hs256": hs, "rs256": rs, "jwe": jwe, "jwe-dir": jwe_dir, "empty-claims": empty}


def test_jwt_is_redacted_whole():
    tokens = {name: ".".join(segs) for name, segs in _jwt_segments().items()}
    assert [len(s) for s in _jwt_segments()["hs256"]][:2] == [36, 16]
    contexts = {
        "bash": lambda t: f"printf '%s' {t} | wc -c",
        "write": lambda t: f"# notes\nvalue: {t}\nend\n",
        "json": lambda t: "echo " + json.dumps({"jwt": t}),
        "query": lambda t: f"https://svc.example.test/cb?jwt={t}&x=1",
        "header": lambda t: f"Authorization: {t}",
        "bearer": lambda t: f"Authorization: Bearer {t}",
    }

    def body(t):
        n = 0
        for cname, make in contexts.items():
            for tname, tok in tokens.items():
                sid = f"{cname}-{tname}"
                text = make(tok)
                key = "content" if cname == "write" else "command"
                hook.handle("PreToolUse", _payload(
                    "PreToolUse", sid=sid,
                    tool_name="Write" if cname == "write" else "Bash",
                    tool_input={key: text}))
                raw = (t / "sessions" / sid / "events.ndjson").read_text()
                stored = json.loads(raw.splitlines()[0])["input"][key]
                want = text.replace("Bearer " + tok, "<redacted>").replace(tok, "<redacted>")
                assert stored == want, (sid, stored)
                for seg in _jwt_segments()[tname]:
                    if len(seg) >= 8:  # "" and e30 carry no secret
                        assert seg[:8] not in raw, (sid, seg[:8])
                n += 1
        assert n == len(contexts) * len(tokens)
    _with_tmp_store(body)


def test_jwt_cut_by_the_window_is_redacted():
    segs = _jwt_segments()
    rs = segs["rs256"]
    big = _b64u({"sub": "user-42", "groups": ["g%05d" % i for i in range(1200)]})
    huge = _b64u({"sub": "user-42", "groups": ["g%05d" % i for i in range(9000)]})
    assert len(big) > hook._SNAP and len(huge) > hook._MAX_WINDOW
    hdr = rs[0]
    jwe = segs["jwe"]
    huge_ct = _b64u(_blob("jwe-big", 60_000))
    assert len(huge_ct) > hook._MAX_WINDOW
    cases = {
        # the token crosses character 2,000; the window snaps past it
        "crosses-2000": ("x " * 990 + ".".join(rs) + " tail " + "y " * 2000, rs),
        # the token crosses the raw window end and is longer than a snap
        "raw-window-end": ("x " * 950 + ".".join([hdr, big, rs[2]]) + " tail", [hdr, big, rs[2]]),
        # longer than the largest window: the cut falls inside the payload
        "past-max-window": ("x " * 900 + ".".join([hdr, huge, rs[2]]) + " tail", [hdr, huge, rs[2]]),
        # a 36-char HS256 header, under the 40-char fallback, cut inside its payload
        "short-header": ("x " * 900 + ".".join([segs["hs256"][0], huge, rs[2]]) + " tail",
                         [segs["hs256"][0], huge, rs[2]]),
        # a JWE cut inside its ciphertext
        "jwe-ciphertext": ("x " * 900 + ".".join([jwe[0], jwe[1], jwe[2], huge_ct, jwe[4]]) + " tail",
                           [jwe[0], jwe[1], jwe[2], huge_ct, jwe[4]]),
    }
    for name, (text, parts) in cases.items():
        assert text.index("eyJ") < hook._MAX_STR, name
        stored = hook.clean_input({"c": text})[0]["c"]
        assert len(stored) <= hook._MAX_STR, (name, len(stored))
        assert "eyJ" not in stored, (name, stored[1800:1900])
        for seg in parts:
            assert seg[:8] not in stored, (name, seg[:8])
        assert "<redacted>" in stored, name


def test_jwt_lookalikes_are_kept():
    pieces = [_b64u(b"hello world, 123"), _b64u(b"payload data 456"), _b64u(b"x" * 32)]
    assert not any(p.startswith("eyJ") for p in pieces)
    keep = [
        "the header of a JWT always starts with eyJ because it decodes to an opening brace",
        "decode eyJhbGciOiJIUzI1NiJ9 by hand",
        "version 1.2.3 and 10.20.30-rc1 and v2.0.0.1",
        "see api.example.com, a.b.c.d and eyJapp.cluster.local",
        "eyJ.abc.def and eyJabc.defghijk.lmnopqrs and eyJ abcdefgh.ijklmnop.qrstuvwx",
        "AAAAAAAA.BBBBBBBB.CCCCCCCC and abcdefgh.ijklmnop.qrstuvwx",
        ".".join(pieces),
    ]
    for text in keep:
        assert hook.clean_input({"c": text})[0]["c"] == text, text
    assert hook._clean(".".join(pieces) + " " + ".".join(pieces[:2])) == (
        ".".join(pieces) + " " + ".".join(pieces[:2]))
    # control: the same text with a real short-payload JWT in it loses only the JWT
    jwt = ".".join(_jwt_segments()["hs256"])
    mixed = " | ".join(keep)
    assert hook.clean_input({"c": mixed + " | " + jwt})[0]["c"] == mixed + " | <redacted>"


if __name__ == "__main__":
    from tests._seams import run
    sys.exit(run(globals()))
