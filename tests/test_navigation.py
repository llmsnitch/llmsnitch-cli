#!/usr/bin/env python3
"""Tests for session navigation: ordering, prefix resolution, summarize fields,
list/show filters, and gate latest-session selection. Stdlib only."""

import io
import json
import os
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import cli, gate, store  # noqa: E402
from tests._seams import with_tmp  # noqa: E402


def _seed(store_root, sid, meta=None, evs=()):
    """Write meta.json and events.ndjson for sid under store_root/sessions/."""
    d = store_root / "sessions" / sid
    d.mkdir(parents=True, exist_ok=True)
    if meta is not None:
        (d / "meta.json").write_text(json.dumps(meta))
    with open(d / "events.ndjson", "a") as f:
        for ev in evs:
            f.write(json.dumps(ev) + "\n")
    return d


def _with_store(fn):
    def body(t, _delivered, _errors):
        sr = t / "store"
        sr.mkdir()
        fn(sr)
    with_tmp(body, store=True)


# --- ordering ---

def test_list_sessions_order_by_started_at():
    """Meta started_at beats first-event ts and dir mtime for sort order."""
    def body(sr):
        now = time.time()
        _seed(sr, "new", {"started_at": now - 100})
        _seed(sr, "old", {"started_at": now - 500})
        _seed(sr, "mid", {"started_at": now - 300})
        order = [sid for sid, _ in store.list_sessions()]
        assert order == ["new", "mid", "old"], order
    _with_store(body)


def test_list_sessions_nometa_uses_first_event_ts():
    """A session with no meta falls back to the first event's ts."""
    def body(sr):
        now = time.time()
        _seed(sr, "a-meta", {"started_at": now - 100})
        _seed(sr, "b-nometa", None, [{"ts": now - 200, "event": "PreToolUse"}])
        order = [sid for sid, _ in store.list_sessions()]
        assert order == ["a-meta", "b-nometa"], order
    _with_store(body)


def test_list_sessions_mtime_bump_ignored_when_meta_exists():
    """Bumping dir mtime must not reorder sessions that have meta started_at."""
    def body(sr):
        now = time.time()
        _seed(sr, "recent", {"started_at": now - 60})
        old_dir = _seed(sr, "aged", {"started_at": now - 3600})
        # Bump aged to a very recent mtime — must stay second.
        os.utime(old_dir, (now + 100, now + 100))
        order = [sid for sid, _ in store.list_sessions()]
        assert order == ["recent", "aged"], order
    _with_store(body)


def test_list_sessions_no_meta_no_events_falls_to_mtime():
    """A session with no meta and no valid events falls back to dir mtime."""
    def body(sr):
        now = time.time()
        _seed(sr, "meta-only", {"started_at": now - 200})
        empty_dir = _seed(sr, "empty", None, [])  # no meta, no events
        # Set empty dir mtime to very recent → should float above meta-only.
        os.utime(empty_dir, (now - 50, now - 50))
        order = [sid for sid, _ in store.list_sessions()]
        assert order[0] == "empty" and order[1] == "meta-only", order
    _with_store(body)


# --- resolve_session ---

def test_resolve_exact_match():
    def body(sr):
        _seed(sr, "abc", {"started_at": 1.0})
        _seed(sr, "abcd", {"started_at": 2.0})
        # Exact "abc" must not be ambiguous even though "abcd" starts with "abc".
        assert store.resolve_session("abc") == "abc"
        assert store.resolve_session("abcd") == "abcd"
    _with_store(body)


def test_resolve_unique_prefix():
    def body(sr):
        _seed(sr, "aaaa1111-old", {"started_at": 1.0})
        _seed(sr, "aaaa2222-new", {"started_at": 2.0})
        assert store.resolve_session("aaaa1") == "aaaa1111-old"
        assert store.resolve_session("aaaa2") == "aaaa2222-new"
    _with_store(body)


def test_resolve_no_match_returns_none():
    def body(sr):
        _seed(sr, "xyzzy", {"started_at": 1.0})
        assert store.resolve_session("zzzz") is None
    _with_store(body)


def test_resolve_ambiguous_raises():
    def body(sr):
        _seed(sr, "aaaa1111-old", {"started_at": 1.0})
        _seed(sr, "aaaa2222-new", {"started_at": 2.0})
        try:
            store.resolve_session("aaaa")
            assert False, "must raise AmbiguousSession"
        except store.AmbiguousSession as e:
            assert sorted(e.candidates) == ["aaaa1111-old", "aaaa2222-new"], e.candidates
    _with_store(body)


# --- summarize new fields ---

def test_summarize_posttoolusefailure_counts_tool_calls():
    """PostToolUseFailure increments tool_calls (not just PostToolUse)."""
    def body(sr):
        now = time.time()
        _seed(sr, "s1", {"started_at": now}, [
            {"ts": now, "event": "PostToolUse", "tool": "Read", "error": False},
            {"ts": now + 1, "event": "PostToolUseFailure", "tool": "Bash", "error": True},
        ])
        s = store.summarize("s1")
        assert s["tool_calls"] == 2, s["tool_calls"]
        assert s["errors"] == 1, s["errors"]
    _with_store(body)


def test_summarize_interrupted_excluded_from_errors():
    """Interrupted PostToolUseFailure rows add to interrupted, not errors."""
    def body(sr):
        now = time.time()
        _seed(sr, "s1", {"started_at": now}, [
            {"ts": now, "event": "PostToolUseFailure", "tool": "Bash",
             "error": False, "interrupted": True},
        ])
        s = store.summarize("s1")
        assert s["tool_calls"] == 1, s["tool_calls"]
        assert s["errors"] == 0, s["errors"]
        assert s["interrupted"] == 1, s["interrupted"]
    _with_store(body)


def test_summarize_denied():
    """PermissionDenied events are counted in 'denied'."""
    def body(sr):
        now = time.time()
        _seed(sr, "s1", {"started_at": now}, [
            {"ts": now, "event": "PermissionDenied", "tool": "Bash", "reason": "no"},
            {"ts": now + 1, "event": "PermissionDenied", "tool": "Read", "reason": "no"},
        ])
        s = store.summarize("s1")
        assert s["denied"] == 2, s["denied"]
        assert s["tool_calls"] == 0, s["tool_calls"]
    _with_store(body)


def test_summarize_agents():
    """PostToolUse/PostToolUseFailure rows with agent_type populate agents dict."""
    def body(sr):
        now = time.time()
        _seed(sr, "s1", {"started_at": now}, [
            {"ts": now, "event": "PostToolUse", "tool": "Read", "error": False,
             "agent_id": "a1", "agent_type": "tester"},
            {"ts": now + 1, "event": "PostToolUseFailure", "tool": "Bash", "error": True,
             "agent_id": "a1", "agent_type": "tester"},
            # SubagentStop carries agent_type but is NOT a tool call — must not count.
            {"ts": now + 2, "event": "SubagentStop", "agent_id": "a1",
             "agent_type": "tester", "cost_usd": 0.5},
        ])
        s = store.summarize("s1")
        assert s["agents"] == {"tester": 2}, s["agents"]
    _with_store(body)


def test_summarize_subagent_cost():
    """SubagentStop cost_usd accumulates in subagent_cost_usd and adds to cost_usd."""
    def body(sr):
        now = time.time()
        _seed(sr, "s1", {"started_at": now, "cost_usd": 2.0}, [
            {"ts": now, "event": "SubagentStop", "agent_id": "a1",
             "agent_type": "t", "cost_usd": 1.5},
        ])
        s = store.summarize("s1")
        assert s["subagent_cost_usd"] == 1.5, s["subagent_cost_usd"]
        assert s["cost_usd"] == 3.5, s["cost_usd"]
    _with_store(body)


def test_summarize_no_cost_returns_none():
    """cost_usd is None when neither meta nor subagent contribute."""
    def body(sr):
        _seed(sr, "s1", {"started_at": 1.0})
        s = store.summarize("s1")
        assert s["cost_usd"] is None, s["cost_usd"]
        assert s["subagent_cost_usd"] is None, s["subagent_cost_usd"]
    _with_store(body)


def test_summarize_meta_cost_none_plus_subagent():
    """meta cost_usd=None + subagent contributes subagent-only total."""
    def body(sr):
        now = time.time()
        _seed(sr, "s1", {"started_at": now, "cost_usd": None}, [
            {"ts": now, "event": "SubagentStop", "cost_usd": 0.75},
        ])
        s = store.summarize("s1")
        assert s["cost_usd"] == 0.75, s["cost_usd"]
    _with_store(body)


# --- cmd_list ---

def test_cmd_list_header_and_output():
    """cmd_list produces a header with HARNESS and rows for each session."""
    def body(sr):
        now = time.time()
        _seed(sr, "s1", {"started_at": now, "harness": "claude-code"})
        out = io.StringIO()
        rc = cli.cmd_list(out)
        text = out.getvalue()
        assert rc == 0, rc
        assert "HARNESS" in text, text
        assert "claude-code" in text, text
    _with_store(body)


def test_cmd_list_unique_ids_min_8():
    """Displayed IDs are unique and at least 8 chars (or the full short id)."""
    def body(sr):
        now = time.time()
        _seed(sr, "aaaa2222-new", {"started_at": now - 10, "harness": "claude-code"})
        _seed(sr, "aaaa1111-old", {"started_at": now - 100, "harness": "claude-code"})
        _seed(sr, "bbbb-session", {"started_at": now - 50, "harness": "claude-code"})
        out = io.StringIO()
        cli.cmd_list(out)
        rows = [ln.split()[0] for ln in out.getvalue().splitlines()[1:]
                if ln and not ln.startswith("note")]
        assert len(rows) == len(set(rows)), f"collisions: {rows}"
        all_sids = ["aaaa2222-new", "aaaa1111-old", "bbbb-session"]
        assert all(any(r2.startswith(r) for r2 in all_sids) for r in rows), rows
        # aaaa2222 vs aaaa1111 differ at char 4 → min-8 prefix: aaaa2222, aaaa1111
        assert any(r == "aaaa2222" for r in rows), rows
        assert any(r == "aaaa1111" for r in rows), rows
    _with_store(body)


def test_cmd_list_since_filter():
    """--since Nh keeps only sessions started within the last N hours."""
    def body(sr):
        now = time.time()
        _seed(sr, "recent", {"started_at": now - 600, "harness": "claude-code"})   # 10 min
        _seed(sr, "twohr", {"started_at": now - 7200, "harness": "claude-code"})   # 2 h
        out = io.StringIO()
        rc = cli.cmd_list(out, ["--since", "1h"])
        text = out.getvalue()
        assert rc == 0, rc
        # "recent" is within 1h; "twohr" is not
        data_lines = [ln for ln in text.splitlines()[1:] if ln and not ln.startswith("note")]
        assert len(data_lines) == 1, text
    _with_store(body)


def test_cmd_list_since_days():
    """--since Nd filters by days."""
    def body(sr):
        now = time.time()
        _seed(sr, "today", {"started_at": now - 3600, "harness": "claude-code"})
        _seed(sr, "oldweek", {"started_at": now - 8 * 86400, "harness": "claude-code"})
        out = io.StringIO()
        cli.cmd_list(out, ["--since", "2d"])
        text = out.getvalue()
        data = [ln for ln in text.splitlines()[1:] if ln and not ln.startswith("note")]
        assert len(data) == 1, text
    _with_store(body)


def test_cmd_list_harness_filter():
    """--harness NAME shows only sessions with that exact harness."""
    def body(sr):
        now = time.time()
        _seed(sr, "cc-sess", {"started_at": now - 10, "harness": "claude-code"})
        _seed(sr, "cx-sess", {"started_at": now - 20, "harness": "codex"})
        out = io.StringIO()
        rc = cli.cmd_list(out, ["--harness", "codex"])
        text = out.getvalue()
        assert rc == 0, rc
        data = [ln for ln in text.splitlines()[1:] if ln and not ln.startswith("note")]
        assert len(data) == 1, text
        assert "codex" in data[0], data
    _with_store(body)


def test_cmd_list_bad_since_returns_error():
    """--since with invalid format prints [ERROR] and returns 2."""
    def body(sr):
        _seed(sr, "s1", {"started_at": 1.0})
        out = io.StringIO()
        rc = cli.cmd_list(out, ["--since", "badvalue"])
        assert rc == 2, rc
        assert "[ERROR]" in out.getvalue(), out.getvalue()
    _with_store(body)


def test_cmd_list_unknown_option_returns_error():
    """Unknown options print [ERROR] and return 2."""
    def body(sr):
        _seed(sr, "s1", {"started_at": 1.0})
        out = io.StringIO()
        rc = cli.cmd_list(out, ["--unknown"])
        assert rc == 2, rc
        assert "[ERROR]" in out.getvalue(), out.getvalue()
    _with_store(body)


# --- cmd_show ---

def test_cmd_show_prefix_resolution():
    """cmd_show resolves a unique prefix to the full session and shows it."""
    def body(sr):
        now = time.time()
        _seed(sr, "prefix-aaa", {"started_at": now})
        out = io.StringIO()
        rc = cli.cmd_show("prefix-a", out)
        assert rc == 0, out.getvalue()
        assert "prefix-aaa" in out.getvalue(), out.getvalue()
    _with_store(body)


def test_cmd_show_ambiguous_returns_error():
    """cmd_show on an ambiguous prefix prints [ERROR] and returns 2."""
    def body(sr):
        now = time.time()
        _seed(sr, "aaaa1111", {"started_at": now - 10})
        _seed(sr, "aaaa2222", {"started_at": now - 20})
        out = io.StringIO()
        rc = cli.cmd_show("aaaa", out)
        assert rc == 2, rc
        assert "ambiguous" in out.getvalue().lower(), out.getvalue()
    _with_store(body)


def test_cmd_show_no_match_returns_error():
    """cmd_show on an unknown token returns 2."""
    def body(sr):
        _seed(sr, "s1", {"started_at": 1.0})
        out = io.StringIO()
        rc = cli.cmd_show("zzzz", out)
        assert rc == 2, rc
        assert "[ERROR]" in out.getvalue(), out.getvalue()
    _with_store(body)


def test_cmd_show_denied_interrupted_agents_lines():
    """cmd_show emits denied/interrupted and by-agent lines when set."""
    def body(sr):
        now = time.time()
        _seed(sr, "sumz", {"started_at": now, "cost_usd": 2.0}, [
            {"ts": now, "event": "PostToolUse", "tool": "Bash", "error": False},
            {"ts": now + 1, "event": "PostToolUseFailure", "tool": "Bash", "error": True},
            {"ts": now + 2, "event": "PostToolUseFailure", "tool": "Bash",
             "error": False, "interrupted": True},
            {"ts": now + 3, "event": "PermissionDenied", "tool": "Bash", "reason": "no"},
            {"ts": now + 4, "event": "PostToolUse", "tool": "Read", "error": False,
             "agent_id": "a1", "agent_type": "tester"},
            {"ts": now + 5, "event": "SubagentStop", "agent_id": "a1",
             "agent_type": "tester", "cost_usd": 1.5},
        ])
        out = io.StringIO()
        rc = cli.cmd_show("sumz", out)
        text = out.getvalue()
        assert rc == 0, text
        assert "denied" in text, text
        assert "interrupted" in text, text
        assert "tester" in text, text
    _with_store(body)


def test_cmd_show_subagent_cost_line():
    """cmd_show prints a subagent cost line when subagent_cost_usd is set."""
    def body(sr):
        now = time.time()
        _seed(sr, "sub1", {"started_at": now, "cost_usd": 1.0}, [
            {"ts": now, "event": "SubagentStop", "cost_usd": 0.5},
        ])
        out = io.StringIO()
        cli.cmd_show("sub1", out)
        text = out.getvalue()
        assert "subagent" in text, text
        assert "0.50" in text, text
    _with_store(body)


# --- gate check latest ---

def test_gate_check_picks_newest_started_session():
    """range=latest must pick the session with the most recent started_at,
    not the one with the most recently bumped dir mtime."""
    def body(sr):
        now = time.time()
        # older in started_at, but we bump its mtime to be the most recent.
        old_dir = _seed(sr, "old-session",
                        {"started_at": now - 5 * 86400, "harness": "claude-code"},
                        [{"ts": now - 5 * 86400, "event": "PostToolUse",
                          "tool": "Bash", "error": False}])
        _seed(sr, "new-session",
              {"started_at": now - 60, "harness": "claude-code"},
              [{"ts": now - 60, "event": "PostToolUse",
                "tool": "Bash", "error": False}])
        os.utime(old_dir, (now + 999, now + 999))
        cfg = dict(gate.DEFAULTS)
        out = io.StringIO()
        gate.cmd_check(cfg, out)
        text = out.getvalue()
        # "new-session" is newest by started_at → picked by range=latest.
        assert "old-session" not in text, text
    _with_store(body)


if __name__ == "__main__":
    from tests._seams import run
    sys.exit(run(globals()))
