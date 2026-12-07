#!/usr/bin/env python3
"""Tests for the hook-witness surfaces: the `witness` command dispatch and
help, the `show` and `recap` lines, and the patrol's worst-code merge.

The Ledger fixtures are built in a tmp `CLAUDE_CONFIG_DIR` (set by
`_seams.with_tmp`); the store is the tmp `LLMSNITCH_DIR`.

Run: python3 tests/test_witness_surfaces.py
"""

import contextlib
import io
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import cli, depaudit, recap, scan, witness  # noqa: E402
from tests._seams import rows, run, with_tmp  # noqa: E402

HOOK = "/Users/x/.local/bin/llmsnitch hook Stop"
CWD = "/Users/x/Repos/proj"


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _sid():
    return str(uuid.uuid4())


class _Ledger:
    """A minimal Claude Code Ledger file for one session."""

    def __init__(self, sid, cwd=CWD):
        self.sid, self.cwd, self.lines = sid, cwd, []

    def _add(self, ts, **kw):
        self.lines.append({"timestamp": _iso(ts), "sessionId": self.sid,
                           "cwd": self.cwd, **kw})

    def prompt(self, ts):
        self._add(ts, type="user", permissionMode="default",
                  message={"role": "user", "content": "hello"})

    def call(self, ts, tid, name="Bash"):
        self._add(ts, type="assistant", message={"content": [
            {"type": "tool_use", "id": tid, "name": name, "input": {"command": "ls"}}]})

    def result(self, ts, tid, err=False):
        self._add(ts, type="user", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": err, "content": "ok"}]})

    def turn(self, ts, hooked=True):
        cmds = [{"command": "/opt/other/stop.sh"}]
        if hooked:
            cmds.append({"command": HOOK})
        self._add(ts, type="system", subtype="stop_hook_summary",
                  hookInfos=cmds, hookErrors=[])

    def write(self, t):
        proj = t / "claude" / "projects" / ("-x" + self.cwd.replace("/", "-"))
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{self.sid}.jsonl").write_text(
            "".join(json.dumps(x) + "\n" for x in self.lines))


def _store(t, sid, t0, ids, harness="claude-code"):
    d = t / "store" / "sessions" / sid
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({
        "session_id": sid, "harness": harness, "cwd": CWD,
        "started_at": t0, "ended_at": t0 + 60}))
    evs = [{"ts": t0 + i, "event": "PreToolUse", "tool": "Bash",
            "input": {"command": "ls"}, "tool_use_id": tid}
           for i, tid in enumerate(ids)]
    evs.append({"ts": t0 + 50, "event": "Stop"})
    (d / "events.ndjson").write_text("".join(json.dumps(e) + "\n" for e in evs))


def _clean_session(t, t0):
    """Stored + Ledger, every call hooked, one rejected call. -> sid"""
    sid = _sid()
    L = _Ledger(sid)
    L.prompt(t0)
    L.call(t0 + 1, "toolu_a1"); L.result(t0 + 2, "toolu_a1")
    L.call(t0 + 3, "toolu_a2"); L.result(t0 + 4, "toolu_a2", err=True)
    L.turn(t0 + 5)
    L.write(t)
    _store(t, sid, t0, ["toolu_a1"])
    return sid


def _missed_session(t, t0):
    """Stored + Ledger, one checked call never reached the hook. -> sid"""
    sid = _sid()
    L = _Ledger(sid)
    L.prompt(t0)
    L.call(t0 + 1, "toolu_b1"); L.result(t0 + 2, "toolu_b1")
    L.call(t0 + 3, "toolu_b2", name="Write"); L.result(t0 + 4, "toolu_b2")
    L.turn(t0 + 5)
    L.write(t)
    _store(t, sid, t0, ["toolu_b1"])
    return sid


def _unhooked_session(t, t0):
    """Ledger only — no store dir: a no_hooks finding. -> sid"""
    sid = _sid()
    L = _Ledger(sid, cwd="/Users/x/Repos/other")
    L.prompt(t0)
    L.call(t0 + 1, "toolu_n1"); L.result(t0 + 2, "toolu_n1")
    L.turn(t0 + 3, hooked=False)
    L.write(t)
    return sid


def _main(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(argv)
    return rc, buf.getvalue()


def _show(sid):
    buf = io.StringIO()
    rc = cli.cmd_show(sid, buf)
    return rc, buf.getvalue().splitlines()


@contextlib.contextmanager
def _stub_depaudit(rc):
    """Pin dep-audit's verdict so the patrol merge is tested in isolation."""
    old = depaudit.cmd_depaudit
    depaudit.cmd_depaudit = lambda argv, out: rc
    try:
        yield
    finally:
        depaudit.cmd_depaudit = old


def _clean_root(t):
    root = t / "clean"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text('{"model": "opus"}')
    return str(root)


# ── cli ───────────────────────────────────────────────────────────────────────

def test_cli_dispatches_witness():
    now = time.time()

    def body(t, _d, _e):
        _clean_session(t, now - 3600)
        rc, out = _main(["witness", "--since", "1d"])
        assert rc == 0, (rc, out)
        assert out.startswith("[OK] 1 session(s) witnessed: 1 turns, 1 calls"), out
        _missed_session(t, now - 1800)
        rc, out = _main(["witness"])
        assert rc == 1, (rc, out)
        assert "[BREACH] 1 Unwitnessed work finding(s)" in out, out
        rc, out = _main(["witness", "--since", "bogus"])
        assert rc == 2 and out.startswith("[ERROR]"), (rc, out)
        rc, out = _main(["witness", "--frobnicate"])
        assert rc == 2 and "[ERROR]" in out, (rc, out)

    with_tmp(body, store=True)


def test_help_lists_witness():
    rc, out = _main(["help"])
    assert rc == 0, rc
    assert "llmsnitch witness [--since Nh|Nd] [ID ...]" in out, out
    assert "Unwitnessed work: Ledger vs hook record (default 7d; exit 0/1/2)" in out, out
    rc, out = _main(["no-such-command"])
    assert rc == 2 and "llmsnitch witness" in out, (rc, out)


# ── show ──────────────────────────────────────────────────────────────────────

def test_show_has_witness_line_after_tools():
    now = time.time()

    def body(t, _d, _e):
        sid = _clean_session(t, now - 3600)
        rc, lines = _show(sid[:8])
        assert rc == 0, lines
        i = next(i for i, ln in enumerate(lines) if ln.startswith("tools"))
        assert lines[i + 1] == ("witness   1/1 turns with the hook · "
                                "1/1 calls hooked (1 rejected before running)"), lines
        assert sum(ln.startswith("witness") for ln in lines) == 1, lines

        sid2 = _missed_session(t, now - 1800)
        rc, lines = _show(sid2)
        i = next(i for i, ln in enumerate(lines) if ln.startswith("tools"))
        assert lines[i + 1] == "witness   1/1 turns with the hook · 1/2 calls hooked", lines

    with_tmp(body, store=True)


def test_show_ledger_gone():
    now = time.time()

    def body(t, _d, _e):
        _clean_session(t, now - 3600)              # the Ledger root exists
        gone = _sid()
        _store(t, gone, now - 86400 * 40, ["toolu_g1"])
        rc, lines = _show(gone)
        assert rc == 0, lines
        i = next(i for i, ln in enumerate(lines) if ln.startswith("tools"))
        assert lines[i + 1] == "witness   Ledger gone (older than ~30 days)", lines

    with_tmp(body, store=True)


def test_show_codex_session_has_no_witness_line():
    now = time.time()

    def body(t, _d, _e):
        sid = _sid()
        _store(t, sid, now - 3600, ["call_1"], harness="codex")
        rc, lines = _show(sid)
        assert rc == 0, lines
        assert any(ln.startswith("harness   codex") for ln in lines), lines
        assert not any(ln.startswith("witness") for ln in lines), lines

    with_tmp(body, store=True)


# ── recap ─────────────────────────────────────────────────────────────────────

def test_recap_line_only_when_not_clean():
    now = time.time()

    def body(t, _d, _e):
        clean = _clean_session(t, now - 3600)
        missed = _missed_session(t, now - 1800)
        codex = _sid()
        _store(t, codex, now - 1200, ["call_1"], harness="codex")
        # A Ledger under the codex sid that would read as a missed call:
        # only the claude-code guard keeps it out of recap.
        L = _Ledger(codex)
        L.prompt(now - 1200)
        L.call(now - 1199, "toolu_cx1"); L.result(now - 1198, "toolu_cx1")
        L.turn(now - 1197)
        L.write(t)
        assert witness.recap_line(codex), "control: codex Ledger must look unclean"
        gone = _sid()
        _store(t, gone, now - 900, ["toolu_g1"])  # stored, no Ledger file
        buf = io.StringIO()
        assert recap.cmd_recap(["--since", "1d"], buf, config_path="/nonexistent") == 0
        out = buf.getvalue()
        blocks = {b.split()[0]: b for b in out.split("== ")[1:]}

        def block(s):
            return next(v for k, v in blocks.items() if s.startswith(k))
        assert "unwitnessed:" not in block(clean), block(clean)
        assert "unwitnessed:" not in block(codex), block(codex)
        assert "unwitnessed:" not in block(gone), block(gone)
        assert (f"unwitnessed: 1 missed call(s) — llmsnitch witness {missed[:8]}\n"
                in block(missed)), block(missed)
        assert out.count("unwitnessed:") == 1, out

    with_tmp(body, store=True)


def test_recap_without_ledger_root():
    """No Ledger root at all: recap still renders, with no witness lines."""
    now = time.time()

    def body(t, _d, _e):
        _store(t, _sid(), now - 600, ["toolu_z1"])
        assert not (t / "claude").exists()
        buf = io.StringIO()
        assert recap.cmd_recap(["--since", "1d"], buf, config_path="/nonexistent") == 0
        assert "unwitnessed:" not in buf.getvalue(), buf.getvalue()
        assert "1 session(s)" in buf.getvalue(), buf.getvalue()

    with_tmp(body, store=True)


# ── patrol ────────────────────────────────────────────────────────────────────

def test_patrol_runs_witness_worst_code_wins():
    now = time.time()

    def body(t, _d, _e):
        root = _clean_root(t)
        # witness 2 (no Ledger root), scan 0, dep-audit 0 -> 2
        with _stub_depaudit(0):
            buf = io.StringIO()
            assert scan.cmd_scan([root, "--patrol"], buf) == 2, buf.getvalue()
            assert "[ERROR] witness:" in buf.getvalue(), buf.getvalue()
        # witness 0 (clean Ledger), scan 0, dep-audit 0 -> 0
        _clean_session(t, now - 3600)
        with _stub_depaudit(0):
            buf = io.StringIO()
            assert scan.cmd_scan([root, "--patrol"], buf) == 0, buf.getvalue()
            assert "[OK] 1 session(s) witnessed" in buf.getvalue(), buf.getvalue()
        # witness 0, dep-audit 2 (real: no bulletin) -> 2
        buf = io.StringIO()
        assert scan.cmd_scan([root, "--patrol"], buf) == 2, buf.getvalue()
        # witness 1 vs dep-audit 2 (real: no bulletin) -> 1
        _missed_session(t, now - 1800)
        buf = io.StringIO()
        assert scan.cmd_scan([root, "--patrol"], buf) == 1, buf.getvalue()
        text = buf.getvalue()
        assert "bulletin missing" in text and "[BREACH] 1 Unwitnessed work" in text, text
        # witness 1, dep-audit 0 -> 1
        with _stub_depaudit(0):
            assert scan.cmd_scan([root, "--patrol"], io.StringIO()) == 1
        # a plain scan never runs witness
        buf = io.StringIO()
        assert scan.cmd_scan([root], buf) == 0, buf.getvalue()
        assert "witness" not in buf.getvalue().lower(), buf.getvalue()

    with_tmp(body, store=True)


def test_patrol_witness_crash_is_operational():
    """witness.patrol never raises: a crash inside it is a 2, never masks a 1."""
    def body(t, _d, _e):
        root = _clean_root(t)
        old = witness.collect

        def boom(**_kw):
            raise RuntimeError("boom")
        witness.collect = boom
        try:
            with _stub_depaudit(0):
                buf = io.StringIO()
                assert scan.cmd_scan([root, "--patrol"], buf) == 2, buf.getvalue()
                assert "[ERROR] witness: patrol failed (RuntimeError)" in buf.getvalue()
            with _stub_depaudit(1):
                assert scan.cmd_scan([root, "--patrol"], io.StringIO()) == 1
        finally:
            witness.collect = old

    with_tmp(body, store=True)


def test_patrol_routes_witness_findings():
    now = time.time()

    def body(t, _d, _e):
        root = _clean_root(t)
        nohooks = _unhooked_session(t, now - 3600)
        missed = _missed_session(t, now - 1800)
        with _stub_depaudit(0):
            assert scan.cmd_scan([root, "--patrol"], io.StringIO()) == 1
        w = [r for r in rows(t) if r.get("category") == "unwitnessed_work"]
        assert len(w) == 2, w
        assert all(r["surface"] == "hook-witness" for r in w), w
        assert {r["actor_bucket"] for r in w} == {
            f"claude-code:{nohooks[:8]}", f"claude-code:{missed[:8]}"}, w
        assert not any(r.get("record_only") for r in w), w
        # a rerun does not route the same findings again
        with _stub_depaudit(0):
            assert scan.cmd_scan([root, "--patrol"], io.StringIO()) == 1
        assert len([r for r in rows(t) if r.get("category") == "unwitnessed_work"]) == 2
        state = t / "store" / "witness-state.json"
        assert state.exists() and (os.stat(state).st_mode & 0o777) == 0o600

    with_tmp(body, store=True)


if __name__ == "__main__":
    sys.exit(run(globals()))
