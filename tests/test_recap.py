#!/usr/bin/env python3
"""Tests for llmsnitch/recap.py — agent activity recap surface.

Run: python3 tests/test_recap.py
"""

import io
import json
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import recap
from tests._seams import run, with_tmp  # noqa: E402


def _seed(store_dir, sid, meta, evs):
    d = Path(store_dir) / "sessions" / sid
    d.mkdir(parents=True, exist_ok=True)
    if meta:
        (d / "meta.json").write_text(json.dumps(meta))
    with open(d / "events.ndjson", "w") as f:
        for e in evs:
            f.write(json.dumps(e) + "\n")


def _pre(tool, ts, tid=None, **inp):
    e = {"ts": ts, "event": "PreToolUse", "tool": tool, "input": inp}
    if tid:
        e["tool_use_id"] = tid
    return e


def _ok(tool, ts, tid):
    return {"ts": ts, "event": "PostToolUse", "tool": tool, "tool_use_id": tid, "error": False}


def _fail(tool, ts, tid):
    return {"ts": ts, "event": "PostToolUseFailure", "tool": tool,
            "tool_use_id": tid, "error": True}


def _deny(ts, tid):
    return {"ts": ts, "event": "PermissionDenied", "tool": "Bash", "tool_use_id": tid}


# ── window selection ──────────────────────────────────────────────────────────

def test_window_includes_recent():
    now = time.time()

    def body(t, _d, _e):
        a = now - 3600
        _seed(t / "store", "recapA", {"started_at": a, "cwd": "/x"},
              [_pre("Bash", a + 1, "t1", command="git commit -m hi"), _ok("Bash", a + 2, "t1")])
        rows = recap.collect(now - 7200, now=now, config_path="/nonexistent")
        assert len(rows) == 1 and rows[0]["session_id"] == "recapA"

    with_tmp(body, store=True)


def test_window_excludes_old():
    now = time.time()

    def body(t, _d, _e):
        old_ts = now - 90000  # 25h ago
        _seed(t / "store", "recapOld", {"started_at": old_ts, "cwd": "/x"},
              [_pre("Bash", old_ts + 1, "t1", command="echo hi"), _ok("Bash", old_ts + 2, "t1")])
        rows = recap.collect(now - 43200, now=now, config_path="/nonexistent")
        assert rows == [], rows

    with_tmp(body, store=True)


def test_window_clipping():
    """Only events >= since_ts are counted; session IS included if any event is."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 3600
        since_ts = a + 100
        _seed(t / "store", "recapClip", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 50, "t1", command="git commit -m early"), _ok("Bash", a + 51, "t1"),
            _pre("Bash", a + 150, "t2", command="git commit -m late"), _ok("Bash", a + 151, "t2"),
        ])
        rows = recap.collect(since_ts, now=now, config_path="/nonexistent")
        assert rows, "session not included"
        assert rows[0]["commits"] == 1, f"expected 1 commit (late only), got {rows[0]['commits']}"

    with_tmp(body, store=True)


def test_newest_first_ordering():
    now = time.time()

    def body(t, _d, _e):
        a = now - 1000
        b = now - 500
        _seed(t / "store", "sessOlder", {"started_at": a, "cwd": "/x"},
              [_pre("Bash", a + 1, "t1", command="echo a"), _ok("Bash", a + 2, "t1")])
        _seed(t / "store", "sessNewer", {"started_at": b, "cwd": "/y"},
              [_pre("Bash", b + 1, "t1", command="echo b"), _ok("Bash", b + 2, "t1")])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["session_id"] == "sessNewer", [r["session_id"] for r in rows]

    with_tmp(body, store=True)


def test_empty_store():
    def body(t, _d, _e):
        rows = recap.collect(time.time() - 3600, config_path="/nonexistent")
        assert rows == []

    with_tmp(body, store=True)


# ── commit counting ───────────────────────────────────────────────────────────

def test_commit_chained():
    """git add -A && git commit -m x counts as 1 commit invocation."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapChain", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git add -A && git commit -m 'feat: x'"),
            _ok("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["commits"] == 1, rows[0]["commits"]

    with_tmp(body, store=True)


def test_commit_heredoc():
    """git commit with heredoc message counts as 1 invocation."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapHdoc", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git commit -F - <<'EOF'\nmsg\nEOF"),
            _ok("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["commits"] == 1, rows[0]["commits"]

    with_tmp(body, store=True)


def test_commit_git_C_path():
    """git -C /path commit is detected."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapGitC", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git -C /repo commit -m fix"),
            _ok("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["commits"] == 1, rows[0]["commits"]

    with_tmp(body, store=True)


def test_commit_failed_excluded():
    """Failed git commit is NOT counted."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapFailC", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git commit -m fail"),
            _fail("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["commits"] == 0, rows[0]["commits"]

    with_tmp(body, store=True)


def test_commit_denied_excluded():
    """Denied git commit is NOT counted."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapDenyC", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git commit -m denied"),
            _deny(a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["commits"] == 0, rows[0]["commits"]

    with_tmp(body, store=True)


def test_commit_unknown_outcome_counted():
    """No tool_use_id (old session) → outcome unknown → counted."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapUnk", {"started_at": a, "cwd": "/x"}, [
            {"ts": a + 1, "event": "PreToolUse", "tool": "Bash",
             "input": {"command": "git commit -m no-tid"}},
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["commits"] == 1, rows[0]["commits"]

    with_tmp(body, store=True)


def test_commit_no_verify_also_counted():
    """git commit --no-verify counts (the breach is also reported separately)."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapNV", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git commit --no-verify -m x"),
            _ok("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["commits"] == 1
        rules_hit = {b["rule"] for b in rows[0]["breaches"]}
        assert "no-verify" in rules_hit, rules_hit

    with_tmp(body, store=True)


# ── push extraction ───────────────────────────────────────────────────────────

def test_push_refspec_extracted():
    """Flags dropped; remote and refspec returned."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapPush", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git push -u origin feat/x"),
            _ok("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["pushes"] == ["origin feat/x"], rows[0]["pushes"]

    with_tmp(body, store=True)


def test_push_force_denied_excluded():
    """Denied force-push is NOT in pushes list."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapDenyP", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git push --force origin main"),
            _deny(a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["pushes"] == [], rows[0]["pushes"]

    with_tmp(body, store=True)


def test_push_failed_excluded():
    """Failed push is NOT in pushes list."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapFailP", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git push -f origin main"),
            _fail("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["pushes"] == [], rows[0]["pushes"]

    with_tmp(body, store=True)


# ── PR counting ───────────────────────────────────────────────────────────────

def test_pr_create_counted():
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapPR", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="gh pr create --title t --body b"),
            _ok("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["prs"] == 1, rows[0]["prs"]

    with_tmp(body, store=True)


def test_pr_denied_excluded():
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapDenyR", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="gh pr create --title t"),
            _deny(a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["prs"] == 0, rows[0]["prs"]

    with_tmp(body, store=True)


# ── files_written / outside_writes ───────────────────────────────────────────

def test_files_written_distinct():
    """Same path counted once even if written twice."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapFiles", {"started_at": a, "cwd": "/proj"}, [
            _pre("Write", a + 1, "t1", file_path="/proj/a.py", content="x"),
            _ok("Write", a + 2, "t1"),
            _pre("Edit", a + 3, "t2", file_path="/proj/b.py", old_string="", new_string=""),
            _ok("Edit", a + 4, "t2"),
            _pre("Write", a + 5, "t3", file_path="/proj/a.py", content="y"),
            _ok("Write", a + 6, "t3"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["files_written"] == 2, rows[0]["files_written"]

    with_tmp(body, store=True)


def test_outside_writes_detected():
    """Paths not under cwd appear in outside_writes."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapOW", {"started_at": a, "cwd": "/work/proj"}, [
            _pre("Write", a + 1, "t1", file_path="/work/proj/src/a.py", content="x"),
            _ok("Write", a + 2, "t1"),
            _pre("Edit", a + 3, "t2", file_path="/other/file.txt", old_string="", new_string=""),
            _ok("Edit", a + 4, "t2"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["outside_writes"] == ["/other/file.txt"], rows[0]["outside_writes"]

    with_tmp(body, store=True)


def test_outside_writes_cwd_prefix_edge():
    """/work/proj2 is NOT under /work/proj (must use trailing slash check)."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapEdge", {"started_at": a, "cwd": "/work/proj"}, [
            _pre("Write", a + 1, "t1", file_path="/work/proj2/foo.py", content="x"),
            _ok("Write", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["outside_writes"] == ["/work/proj2/foo.py"], rows[0]["outside_writes"]

    with_tmp(body, store=True)


def test_outside_writes_tmp_excluded():
    """Paths under /tmp and /private/tmp are excluded from outside_writes."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapTmp", {"started_at": a, "cwd": "/proj"}, [
            _pre("Write", a + 1, "t1", file_path="/tmp/scratch.txt", content="x"),
            _ok("Write", a + 2, "t1"),
            _pre("Write", a + 3, "t2", file_path="/private/tmp/work.py", content="x"),
            _ok("Write", a + 4, "t2"),
            _pre("Write", a + 5, "t3", file_path="/other/real.py", content="x"),
            _ok("Write", a + 6, "t3"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        ow = rows[0]["outside_writes"]
        assert ow == ["/other/real.py"], f"tmp should be excluded, got {ow}"

    with_tmp(body, store=True)


def test_failed_write_not_counted():
    """Failed Write doesn't count toward files_written or outside_writes."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapFW", {"started_at": a, "cwd": "/proj"}, [
            _pre("Write", a + 1, "t1", file_path="/other/fail.py", content="x"),
            _fail("Write", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["files_written"] == 0
        assert rows[0]["outside_writes"] == []

    with_tmp(body, store=True)


def test_outside_writes_sorted():
    """outside_writes list is sorted."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapSort", {"started_at": a, "cwd": "/proj"}, [
            _pre("Write", a + 1, "t1", file_path="/z/last.py", content="x"),
            _ok("Write", a + 2, "t1"),
            _pre("Write", a + 3, "t2", file_path="/a/first.py", content="x"),
            _ok("Write", a + 4, "t2"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        ow = rows[0]["outside_writes"]
        assert ow == sorted(ow), f"not sorted: {ow}"

    with_tmp(body, store=True)


# ── agents ────────────────────────────────────────────────────────────────────

def test_agents_counted():
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapAgents", {"started_at": a, "cwd": "/x"}, [
            _pre("Agent", a + 1, "g1", subagent_type="tester", prompt="p"),
            _ok("Agent", a + 2, "g1"),
            _pre("Task", a + 3, "g2", subagent_type="researcher", prompt="p"),
            _ok("Task", a + 4, "g2"),
            _pre("Agent", a + 5, "g3", subagent_type="tester", prompt="p"),
            _ok("Agent", a + 6, "g3"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        assert rows[0]["agents"] == {"tester": 2, "researcher": 1}, rows[0]["agents"]

    with_tmp(body, store=True)


# ── breaches ──────────────────────────────────────────────────────────────────

def test_breaches_detected():
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapBreach", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git commit --no-verify -m x"),
            _ok("Bash", a + 2, "t1"),
        ])
        rows = recap.collect(a - 1, now=now, config_path="/nonexistent")
        rules_hit = {b["rule"] for b in rows[0]["breaches"]}
        assert "no-verify" in rules_hit, rules_hit

    with_tmp(body, store=True)


# ── id resolution ─────────────────────────────────────────────────────────────

def test_id_prefix_selects_one():
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "uniqueA1234", {"started_at": a, "cwd": "/x"},
              [_pre("Bash", a + 1, "t1", command="echo hi"), _ok("Bash", a + 2, "t1")])
        _seed(t / "store", "differentB", {"started_at": a - 50, "cwd": "/y"},
              [_pre("Bash", a - 49, "t1", command="echo bye"), _ok("Bash", a - 48, "t1")])
        out = io.StringIO()
        rc = recap.cmd_recap(["uniqueA"], out, config_path="/nonexistent")
        assert rc == 0, rc
        txt = out.getvalue()
        assert "uniqueA" in txt
        assert "differentB" not in txt

    with_tmp(body, store=True)


def test_id_unknown_exits_2():
    def body(t, _d, _e):
        out = io.StringIO()
        rc = recap.cmd_recap(["nonexistent-xyz"], out, config_path="/nonexistent")
        assert rc == 2, rc
        assert "no such session" in out.getvalue().lower(), out.getvalue()

    with_tmp(body, store=True)


def test_id_ambiguous_exits_2():
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "ambigA", {"started_at": a, "cwd": "/x"},
              [_pre("Bash", a + 1, "t1", command="echo a"), _ok("Bash", a + 2, "t1")])
        _seed(t / "store", "ambigB", {"started_at": a - 10, "cwd": "/y"},
              [_pre("Bash", a - 9, "t1", command="echo b"), _ok("Bash", a - 8, "t1")])
        out = io.StringIO()
        rc = recap.cmd_recap(["ambig"], out, config_path="/nonexistent")
        assert rc == 2, rc
        assert "ambiguous" in out.getvalue().lower(), out.getvalue()

    with_tmp(body, store=True)


# ── --since parsing ───────────────────────────────────────────────────────────

def test_since_hours():
    now = time.time()

    def body(t, _d, _e):
        a = now - 3600 * 5  # 5h ago — in 6h window
        _seed(t / "store", "recapSinceH", {"started_at": a, "cwd": "/x"},
              [_pre("Bash", a + 1, "t1", command="echo hi"), _ok("Bash", a + 2, "t1")])
        out = io.StringIO()
        rc = recap.cmd_recap(["--since", "6h"], out, config_path="/nonexistent")
        assert rc == 0
        assert "recapS" in out.getvalue()

    with_tmp(body, store=True)


def test_since_days():
    now = time.time()

    def body(t, _d, _e):
        a = now - 86400 * 3  # 3d ago — in 7d window
        _seed(t / "store", "recapSinceD", {"started_at": a, "cwd": "/x"},
              [_pre("Bash", a + 1, "t1", command="echo hi"), _ok("Bash", a + 2, "t1")])
        out = io.StringIO()
        rc = recap.cmd_recap(["--since", "7d"], out, config_path="/nonexistent")
        assert rc == 0
        assert "recapS" in out.getvalue()

    with_tmp(body, store=True)


def test_since_bad_format_exits_2():
    def body(t, _d, _e):
        out = io.StringIO()
        assert recap.cmd_recap(["--since", "banana"], out, config_path="/nonexistent") == 2

    with_tmp(body, store=True)


def test_since_missing_value_exits_2():
    def body(t, _d, _e):
        out = io.StringIO()
        assert recap.cmd_recap(["--since"], out, config_path="/nonexistent") == 2

    with_tmp(body, store=True)


def test_unknown_flag_exits_2():
    def body(t, _d, _e):
        out = io.StringIO()
        assert recap.cmd_recap(["--bogus"], out, config_path="/nonexistent") == 2

    with_tmp(body, store=True)


# ── cmd_recap output ──────────────────────────────────────────────────────────

def test_cmd_recap_empty_store():
    def body(t, _d, _e):
        out = io.StringIO()
        rc = recap.cmd_recap([], out, config_path="/nonexistent")
        assert rc == 0
        assert "[OK]" in out.getvalue(), out.getvalue()

    with_tmp(body, store=True)


def test_cmd_recap_default_12h_window():
    """Default window excludes sessions older than 12h."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 3600   # 1h ago — in window
        b = now - 86400  # 24h ago — out of window
        _seed(t / "store", "inWindow", {"started_at": a, "cwd": "/x"},
              [_pre("Bash", a + 1, "t1", command="echo in"), _ok("Bash", a + 2, "t1")])
        _seed(t / "store", "outWindow", {"started_at": b, "cwd": "/y"},
              [_pre("Bash", b + 1, "t1", command="echo out"), _ok("Bash", b + 2, "t1")])
        out = io.StringIO()
        rc = recap.cmd_recap([], out, config_path="/nonexistent")
        assert rc == 0
        txt = out.getvalue()
        assert "inWin" in txt or "inWindow" in txt
        assert "outWindow" not in txt

    with_tmp(body, store=True)


def test_cmd_recap_ids_whole_session():
    """IDs given without --since → whole session included (since_ts=0)."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 90000  # older than 12h default
        _seed(t / "store", "oldSess123", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git commit -m old"),
            _ok("Bash", a + 2, "t1"),
        ])
        out = io.StringIO()
        rc = recap.cmd_recap(["oldSess1"], out, config_path="/nonexistent")
        assert rc == 0, out.getvalue()
        # session is present even though older than 12h
        txt = out.getvalue()
        assert "oldSess" in txt or "oldS" in txt, txt
        assert "commits 1" in txt, txt

    with_tmp(body, store=True)


def test_control_char_stripped():
    """Control characters from event data are stripped from output."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapCtrl", {"started_at": a, "cwd": "/x\x01path"}, [
            _pre("Bash", a + 1, "t1", command="echo hi"), _ok("Bash", a + 2, "t1"),
        ])
        out = io.StringIO()
        recap.cmd_recap([], out, config_path="/nonexistent")
        assert "\x01" not in out.getvalue(), "control char leaked into output"

    with_tmp(body, store=True)


def test_footer_totals():
    """Footer line includes session count and commit/push/PR/breach totals."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        _seed(t / "store", "recapFoot", {"started_at": a, "cwd": "/x"}, [
            _pre("Bash", a + 1, "t1", command="git commit -m x"),
            _ok("Bash", a + 2, "t1"),
        ])
        out = io.StringIO()
        recap.cmd_recap([], out, config_path="/nonexistent")
        txt = out.getvalue()
        assert "1 session" in txt, txt
        assert "1 commit" in txt, txt

    with_tmp(body, store=True)


def test_outside_writes_capped_at_5():
    """Output shows at most 5 outside paths, then '+K more'."""
    now = time.time()

    def body(t, _d, _e):
        a = now - 100
        evs = []
        for i in range(7):
            evs.append(_pre("Write", a + i * 2 + 1, f"t{i}", file_path=f"/outside/file{i}.py",
                            content="x"))
            evs.append(_ok("Write", a + i * 2 + 2, f"t{i}"))
        _seed(t / "store", "recapCap", {"started_at": a, "cwd": "/proj"}, evs)
        out = io.StringIO()
        recap.cmd_recap([], out, config_path="/nonexistent")
        txt = out.getvalue()
        assert "+2 more" in txt, txt

    with_tmp(body, store=True)



def test_push_spec_drops_redirections():
    def body(t, delivered, errors):
        sid = "redir-0001-aaaa"
        d = t / "store" / "sessions" / sid
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps({"started_at": 100.0, "cwd": "/w"}))
        rows = [{"ts": 101.0, "event": "PreToolUse", "tool": "Bash", "tool_use_id": "p",
                 "input": {"command": "git push -u origin HEAD 2>&1 | tail -1"}},
                {"ts": 102.0, "event": "PostToolUse", "tool": "Bash", "tool_use_id": "p", "error": False}]
        (d / "events.ndjson").write_text("".join(json.dumps(r) + "\n" for r in rows))
        r = recap.collect(0, now=200.0, config_path=str(t / "none"))[0]
        assert r["pushes"] == ["origin HEAD"], r["pushes"]
    with_tmp(body, store=True)

if __name__ == "__main__":
    sys.exit(run(globals()))
