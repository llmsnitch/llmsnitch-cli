#!/usr/bin/env python3
"""Witness core: Ledger-vs-record turn test, call test, findings, routing.

Every test builds a tmp Ledger tree under CLAUDE_CONFIG_DIR (with_tmp points
it at <tmp>/claude) and a tmp store (LLMSNITCH_DIR). Fixture Ledger lines
mirror real Claude Code shapes: repeated tool_use blocks, thinking blocks,
tool_result content, stop_hook_summary hookInfos/hookErrors.

Run: python3 tests/test_witness.py
"""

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

import llmsnitch  # noqa: E402
from llmsnitch import witness  # noqa: E402
from tests._seams import rows as _rows, run, with_tmp  # noqa: E402

SECRETS = ["SECRET-PROMPT-1", "SECRET-INPUT-2", "SECRET-RESULT-3", "SECRET-THINK-4"]
HOOK = "/Users/x/.local/bin/llmsnitch hook Stop"
CWD = "/Users/x/Repos/proj"


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Ledger:
    def __init__(self, sid=None, cwd=CWD):
        self.sid, self.cwd, self.lines, self.sub = sid or str(uuid.uuid4()), cwd, [], []

    def add(self, ts, sub=False, **kw):
        (self.sub if sub else self.lines).append(
            {"timestamp": iso(ts), "sessionId": self.sid, "cwd": self.cwd, **kw})

    def prompt(self, ts, mode="default"):
        self.add(ts, type="user", permissionMode=mode,
                 message={"role": "user", "content": SECRETS[0]})

    def call(self, ts, tid, name="Bash", sub=False):
        blk = {"type": "tool_use", "id": tid, "name": name, "input": {"command": SECRETS[1]}}
        msg = {"id": "msg_" + tid, "model": "claude-x"}
        self.add(ts, sub, type="assistant",
                 message={**msg, "content": [{"type": "thinking", "thinking": SECRETS[3]}, blk]})
        self.add(ts, sub, type="assistant", message={**msg, "content": [blk]})

    def result(self, ts, tid, err=False, sub=False):
        self.add(ts, sub, type="user", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": err, "content": SECRETS[2]}]})

    def turn(self, ts, hooked=True, erroring=False, cmds=None):
        if cmds is None:
            cmds = [{"command": "/opt/other/stop.sh"},
                    {"command": "/Users/x/llmsnitch-cli/scripts/notify.sh"}]
            if hooked:
                cmds.append({"command": HOOK})
        errs = [f"{HOOK}: exited 127 {SECRETS[2]}"] if erroring else []
        self.add(ts, type="system", subtype="stop_hook_summary", hookInfos=cmds,
                 hookErrors=errs, hookCount=len(cmds))

    def mode(self, ts, m):
        self.add(ts, type="system", subtype="informational", permissionMode=m)

    def away(self, ts):
        self.add(ts, type="system", subtype="away_summary", content=SECRETS[0])

    def write(self, t, raw_tail=""):
        proj = t / "claude" / "projects" / ("-x" + self.cwd.replace("/", "-"))
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{self.sid}.jsonl").write_text(
            "".join(json.dumps(x) + "\n" for x in self.lines) + raw_tail)
        if self.sub:
            sd = proj / self.sid / "subagents" / "nested"
            sd.mkdir(parents=True, exist_ok=True)
            (sd / "agent-1.jsonl").write_text("".join(json.dumps(x) + "\n" for x in self.sub))
        return self.sid


def stored(t, sid, ids=(), with_ids=True, cwd=CWD):
    """Record rows start just before every fixture's Ledger calls (T0), so
    an id row that matches no Ledger call still opens the id era (R4.1)."""
    d = t / "store" / "sessions" / sid
    d.mkdir(parents=True)
    t0 = T0() - 60
    (d / "meta.json").write_text(json.dumps({"session_id": sid, "harness": "claude-code",
                                             "cwd": cwd, "started_at": t0}))
    rows = []
    for i, tid in enumerate(ids):
        r = {"ts": t0 + i, "event": "PreToolUse", "tool": "Bash"}
        if with_ids:
            r["tool_use_id"] = tid
        rows.append(r)
    rows.append({"ts": t0 + 50, "event": "Stop"})
    (d / "events.ndjson").write_text("".join(json.dumps(r) + "\n" for r in rows))


def store_root(t):
    (t / "store" / "sessions").mkdir(parents=True, exist_ok=True)


def T0():
    return float(int(time.time()) - 5 * 3600)    # whole seconds: Ledger ts are ms


def clean_session(t, t0, sid=None):
    L = Ledger(sid)
    L.prompt(t0)
    L.call(t0 + 1, "toolu_a1"); L.result(t0 + 2, "toolu_a1")
    L.turn(t0 + 3)
    L.prompt(t0 + 10)
    L.call(t0 + 11, "toolu_a2"); L.result(t0 + 12, "toolu_a2")
    L.turn(t0 + 13)
    s = L.write(t)
    stored(t, s, ["toolu_a1", "toolu_a2"])
    return s


def nohook_session(t, t0, cwd="/Users/x/Repos/other"):
    L = Ledger(cwd=cwd)
    L.prompt(t0)
    L.call(t0 + 1, "toolu_n1" + str(t0)); L.result(t0 + 2, "toolu_n1" + str(t0))
    L.turn(t0 + 3, hooked=False)
    return L.write(t)


def kinds(rep):
    return [f["kind"] for f in rep["findings"]]


def w(fn):
    def body(t, delivered, errors):
        store_root(t)
        fn(t)
    with_tmp(body, store=True)


def cmd(argv):
    out = io.StringIO()
    rc = witness.cmd_witness(argv, out)
    return rc, out.getvalue()


# --- turn test ---------------------------------------------------------------

def test_turn_test_witnessed_clean():
    def go(t):
        clean_session(t, T0())
        rep = witness.collect()
        assert rep["error"] is None, rep
        assert rep["findings"] == [], rep
        assert (rep["sessions"], rep["turns"], rep["calls"]) == (1, 2, 2), rep
        assert rep["not_comparable"] == [], rep
        rc, out = cmd([])
        assert rc == 0, out
        assert out == ("[OK] 1 session(s) witnessed: 2 turns, 2 calls, build "
                       f"{llmsnitch.build_id()}\n"), out
    w(go)


def test_no_hooks_ledger_without_session():
    def go(t):
        a = nohook_session(t, T0())
        # stored, but no turn ever ended with the hook
        L = Ledger()
        L.prompt(T0() + 3000)
        L.turn(T0() + 3001, hooked=False)
        b = L.write(t)
        stored(t, b)
        # a Ledger with no turn-end and no finished call is not judged
        L = Ledger()
        L.prompt(T0() + 6000)
        L.write(t)
        rep = witness.collect()
        nh = [f for f in rep["findings"] if f["kind"] == "no_hooks"]
        assert len(nh) == 1 and nh[0]["sessions"] == [a, b], rep["findings"]
        assert nh[0]["session_id"] == a and nh[0]["key"] == f"no_hooks|{a}", nh
        assert nh[0]["cwd"] == "/Users/x/Repos/other" and nh[0]["away"] is False, nh
        rc, out = cmd([])
        assert rc == 1, out
        assert "no hooks since " in out and "2 session(s), first " + a[:8] in out, out
        assert "→ re-wire: llmsnitch setup --write (from a plain terminal)" in out, out
    w(go)


def test_no_hooks_stretch_rolls_up():
    def go(t):
        t0 = T0()
        a = nohook_session(t, t0)
        b = nohook_session(t, t0 + 100)
        clean_session(t, t0 + 200)
        c = nohook_session(t, t0 + 300)
        rep = witness.collect()
        nh = [f for f in rep["findings"] if f["kind"] == "no_hooks"]
        assert [f["sessions"] for f in nh] == [[a, b], [c]], nh
        assert nh[0]["ts"] == t0 and nh[1]["ts"] == t0 + 300, nh
        assert [f["key"] for f in nh] == [f"no_hooks|{a}", f"no_hooks|{c}"], nh
        assert rep["sessions"] == 4, rep
    w(go)


def test_record_stopped_partway():
    def go(t):
        t2 = T0()
        L = Ledger()
        L.prompt(t2)
        L.call(t2 + 1, "toolu_s1"); L.result(t2 + 2, "toolu_s1")
        L.turn(t2 + 3)
        L.mode(t2 + 60, "bypassPermissions")
        L.away(t2 + 70)
        L.call(t2 + 120, "toolu_s2"); L.result(t2 + 121, "toolu_s2")
        L.turn(t2 + 122, hooked=False)
        L.turn(t2 + 300, hooked=False)
        s = L.write(t)
        stored(t, s, ["toolu_s1"])
        rep = witness.collect()
        assert kinds(rep) == ["record_stopped"], rep["findings"]
        f = rep["findings"][0]
        d = f["detail"]
        assert (d["last_ts"], d["first_ts"], d["turns_after"]) == (t2 + 3, t2 + 122, 2), d
        assert d["mode_before"] == "default" and d["modes"] == [["bypassPermissions", t2 + 60]], d
        assert f["ts"] == t2 + 3 and f["key"] == f"record_stopped|{s}|{t2 + 3}", f
        assert f["away"] is True, f
        rc, out = cmd([])
        assert rc == 1 and out.count("record stopped partway") == 1, out
        assert "permission mode default → bypassPermissions at" in out, out
        assert "· while you were away" in out, out
        assert "turns after" in out and "→ investigate who changed the hook wiring" in out, out
        assert "missed call" not in out, "unhooked-turn calls are not checked"
    w(go)


def test_hook_erroring():
    def go(t):
        t5 = T0()
        sids = []
        for k in range(2):
            L = Ledger()
            L.prompt(t5 + k * 100)
            L.call(t5 + k * 100 + 1, f"toolu_e{k}"); L.result(t5 + k * 100 + 2, f"toolu_e{k}")
            L.turn(t5 + k * 100 + 3, erroring=True)
            sids.append(L.write(t))
            stored(t, sids[-1], [f"toolu_e{k}"])
        rep = witness.collect()
        assert kinds(rep) == ["hook_erroring"], rep["findings"]
        f = rep["findings"][0]
        assert f["sessions"] == sids and f["key"] == f"hook_erroring|{sids[0]}", f
        assert f["detail"]["erroring_turns"] == 2, f
        rc, out = cmd([])
        assert rc == 1 and "hook erroring since " in out, out
        assert "→ fix the install" in out, out
    w(go)


def test_missed_call():
    def go(t):
        t3 = T0()
        L = Ledger()
        L.prompt(t3)
        L.call(t3 + 1, "toolu_m1"); L.result(t3 + 2, "toolu_m1")
        L.call(t3 + 3, "toolu_m2", name="Write"); L.result(t3 + 4, "toolu_m2")
        L.turn(t3 + 6)
        s = L.write(t)
        stored(t, s, ["toolu_m1"])
        rep = witness.collect()
        assert kinds(rep) == ["missed_call"], rep["findings"]
        f = rep["findings"][0]
        assert f["detail"]["tool"] == "Write" and f["detail"]["call_ts"] == t3 + 3, f
        assert f["detail"]["tool_use_id"] == "toolu_m2", f
        assert f["key"] == f"missed_call|{s}|toolu_m2" and f["ts"] == t3 + 3, f
        assert rep["calls"] == 2, rep
        rc, out = cmd([])
        assert rc == 1 and out.count("missed call") == 1, out
        assert "Write at " in out and "has no hook event" in out, out
        assert f"→ investigate that call: llmsnitch show {s[:8]}" in out, out
    w(go)


def test_rejected_call_not_missed():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_r1"); L.result(t0 + 2, "toolu_r1")
        L.call(t0 + 3, "toolu_r2"); L.result(t0 + 4, "toolu_r2", err=True)
        L.turn(t0 + 5)
        s = L.write(t)
        stored(t, s, ["toolu_r1"])
        rep = witness.collect()
        assert rep["findings"] == [] and rep["calls"] == 1, rep
        assert witness.session_line(s).endswith("1/1 calls hooked (1 rejected before running)")
    w(go)


def test_duplicate_tool_use_counted_once():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_d1"); L.result(t0 + 2, "toolu_d1")
        L.call(t0 + 1, "toolu_d1"); L.result(t0 + 2, "toolu_d1")   # repeated again
        L.call(t0 + 1, "toolu_d1", sub=True)                       # and in a subagent file
        L.turn(t0 + 3)
        s = L.write(t)
        stored(t, s, ["toolu_d1"])
        rep = witness.collect()
        assert rep["calls"] == 1 and rep["findings"] == [], rep
        stored_none = Ledger()
        stored_none.prompt(t0 + 50)
        stored_none.call(t0 + 51, "toolu_d2"); stored_none.result(t0 + 52, "toolu_d2")
        stored_none.call(t0 + 51, "toolu_d2")
        stored_none.turn(t0 + 53)
        s2 = stored_none.write(t)
        stored(t, s2, ["toolu_other"])
        rep = witness.collect()
        assert kinds(rep) == ["missed_call"], rep["findings"]
    w(go)


def test_subagent_calls_count_for_parent():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_p1"); L.result(t0 + 2, "toolu_p1")
        L.call(t0 + 3, "toolu_sub1", name="Grep", sub=True); L.result(t0 + 4, "toolu_sub1", sub=True)
        L.call(t0 + 5, "toolu_sub2", sub=True); L.result(t0 + 6, "toolu_sub2", sub=True)
        L.turn(t0 + 7)
        s = L.write(t)
        stored(t, s, ["toolu_p1", "toolu_sub2"])
        rep = witness.collect()
        assert rep["calls"] == 3 and rep["turns"] == 1, rep
        assert kinds(rep) == ["missed_call"], rep["findings"]
        assert rep["findings"][0]["detail"]["tool"] == "Grep", rep["findings"]
        assert rep["sessions"] == 1, "subagent files are not sessions"
    w(go)


def test_inflight_call_skipped():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_i1"); L.result(t0 + 2, "toolu_i1")
        L.call(t0 + 3, "toolu_i2")                          # no result: in flight
        L.turn(t0 + 4)
        L.prompt(t0 + 10)
        L.call(t0 + 11, "toolu_i3"); L.result(t0 + 12, "toolu_i3")  # no turn-end yet
        s = L.write(t)
        stored(t, s, ["toolu_i1"])
        rep = witness.collect()
        assert rep["findings"] == [] and rep["calls"] == 1, rep
    w(go)


def test_not_comparable_without_ids():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_x1"); L.result(t0 + 2, "toolu_x1")
        L.turn(t0 + 3)
        s = L.write(t)
        stored(t, s, ["toolu_x1"], with_ids=False)
        a = nohook_session(t, t0 + 500)                   # unstored: never "not comparable"
        rep = witness.collect()
        assert rep["not_comparable"] == [s], rep
        assert kinds(rep) == ["no_hooks"] and rep["calls"] == 0, rep
        assert rep["findings"][0]["sessions"] == [a], rep
        rc, out = cmd([])
        assert "call test not comparable: 1 session(s) recorded before tool_use_id capture" in out
        assert witness.session_line(s) == ("witness   1/1 turns with the hook · "
                                           "calls not comparable (recorded before ids)")
        rc, out = cmd([s[:8]])
        assert rc == 0, out
        assert out == ("[OK] 1 session(s) witnessed: 1 turns, 0 calls "
                       "(1 not comparable for the call test), build "
                       f"{llmsnitch.build_id()}\n"), out
    w(go)


def test_away_annotation():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_w1"); L.result(t0 + 2, "toolu_w1")
        L.away(t0 + 5)                                    # before the next prompt: away
        L.turn(t0 + 6)
        L.prompt(t0 + 20)
        L.call(t0 + 21, "toolu_w2"); L.result(t0 + 22, "toolu_w2")
        L.turn(t0 + 23)
        L.prompt(t0 + 40)
        L.away(t0 + 45)                                   # after w2's next prompt: not away
        s = L.write(t)
        stored(t, s, ["toolu_other"])
        rep = witness.collect()
        by = {f["detail"]["tool_use_id"]: f["away"] for f in rep["findings"]}
        assert by == {"toolu_w1": True, "toolu_w2": False}, rep["findings"]
        rc, out = cmd([])
        assert out.count("while you were away") == 1, out
    w(go)


def test_bare_llmsnitch_path_is_not_the_hook():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.turn(t0 + 1, cmds=[{"command": "/Users/x/llmsnitch-cli/scripts/notify.sh"},
                              {"command": "/usr/local/bin/llmsnitch hookify"},
                              {"command": "/usr/local/bin/llmsnitch"}])
        s = L.write(t)
        stored(t, s)
        rep = witness.collect()
        assert kinds(rep) == ["no_hooks"], rep["findings"]
        assert witness.session_line(s).startswith("witness   0/1 turns with the hook"), \
            witness.session_line(s)
    w(go)


def test_claude_config_dir_honoured():
    def go(t):
        assert witness.ledger_root() == t / "claude" / "projects"
        old = os.environ.pop("CLAUDE_CONFIG_DIR")
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(t / "home")
        try:
            assert witness.ledger_root() == t / "home" / ".claude" / "projects"
            os.environ["CLAUDE_CONFIG_DIR"] = ""
            assert witness.ledger_root() == t / "home" / ".claude" / "projects"
        finally:
            os.environ["CLAUDE_CONFIG_DIR"] = old
            os.environ["HOME"] = old_home
        clean_session(t, T0())
        assert witness.collect()["sessions"] == 1
    w(go)


def test_exit_codes_0_1_2():
    def go(t):
        rc, out = cmd([])
        assert rc == 2 and out.startswith("[ERROR] witness: "), out   # no Ledger root yet
        assert witness.collect()["error"], "missing root sets error"
        s = clean_session(t, T0())
        assert cmd([])[0] == 0
        assert cmd([s[:8]])[0] == 0
        assert cmd(["--since", "2d", s])[0] == 0
        nohook_session(t, T0() + 100)
        assert cmd([])[0] == 1
        rc, out = cmd(["--since", "bogus"])
        assert rc == 2 and out == "[ERROR] --since: expected NNh or NNd\n", out
        assert cmd(["--since"])[0] == 2
        assert cmd(["--frob"])[0] == 2
        rc, out = cmd(["zzzzzzzz"])
        assert rc == 2 and "[ERROR]" in out, out
        # a Ledger-only session resolves by Ledger stem prefix
        only = nohook_session(t, T0() + 900)
        rc, out = cmd([only[:8]])
        assert rc == 1 and "1 Claude Code session(s)" in out, out
        # store missing is operational too
        os.rename(t / "store", t / "store-gone")
        rc, out = cmd([])
        assert rc == 2 and "[ERROR]" in out, out
        os.rename(t / "store-gone", t / "store")
        # an unreadable root is operational, never silently empty
        # (deterministic even as root: the root path is a file)
        root = t / "claude" / "projects"
        os.rename(root, t / "claude" / "projects-real")
        root.write_text("not a directory")
        try:
            rc, out = cmd([])
            assert rc == 2 and "unreadable" in out, out
            assert "unreadable" in witness.collect()["error"]
        finally:
            root.unlink()
            os.rename(t / "claude" / "projects-real", root)
        # patrol shares the codes
        buf = io.StringIO()
        assert witness.patrol(buf) == 1, buf.getvalue()
    w(go)


def test_session_line_three_states():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_c1"); L.result(t0 + 2, "toolu_c1")
        L.call(t0 + 3, "toolu_c2"); L.result(t0 + 4, "toolu_c2", err=True)
        L.turn(t0 + 5)
        L.prompt(t0 + 10)
        L.call(t0 + 11, "toolu_c3", sub=True); L.result(t0 + 12, "toolu_c3", sub=True)
        L.turn(t0 + 13)
        s = L.write(t)
        stored(t, s, ["toolu_c1", "toolu_c3"])
        assert witness.session_line(s) == ("witness   2/2 turns with the hook · "
                                           "2/2 calls hooked (1 rejected before running)")
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_y1"); L.result(t0 + 2, "toolu_y1")
        L.turn(t0 + 3)
        n = L.write(t)
        stored(t, n, ["toolu_y1"], with_ids=False)
        assert witness.session_line(n) == ("witness   1/1 turns with the hook · "
                                           "calls not comparable (recorded before ids)")
        g = str(uuid.uuid4())
        stored(t, g, ["toolu_g1"])
        assert witness.session_line(g) == "witness   Ledger gone (older than ~30 days)"
        c = clean_session(t, t0 + 100)
        assert witness.session_line(c) == "witness   2/2 turns with the hook · 2/2 calls hooked"
        # no Ledger root at all: still a line, never a raise
        os.rename(t / "claude", t / "claude-gone")
        assert witness.session_line(c) == "witness   Ledger gone (older than ~30 days)"
    w(go)


def test_recap_line_only_when_not_clean():
    def go(t):
        t0 = T0()
        c = clean_session(t, t0)
        assert witness.recap_line(c) is None
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_s1"); L.result(t0 + 2, "toolu_s1")
        L.turn(t0 + 3)
        L.turn(t0 + 60, hooked=False)
        L.turn(t0 + 90, hooked=False)
        r = L.write(t)
        stored(t, r, ["toolu_s1"])
        line = witness.recap_line(r)
        assert line == (f"unwitnessed: record stopped at {witness._hm(t0 + 3)}, 2 turns after"
                        f" — llmsnitch witness {r[:8]}"), line
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_m1"); L.result(t0 + 2, "toolu_m1")
        L.call(t0 + 3, "toolu_m2"); L.result(t0 + 4, "toolu_m2")
        L.turn(t0 + 5)
        m = L.write(t)
        stored(t, m, ["toolu_zz"])
        assert witness.recap_line(m) == f"unwitnessed: 2 missed call(s) — llmsnitch witness {m[:8]}"
        L = Ledger()
        L.prompt(t0)
        L.turn(t0 + 3, erroring=True)
        e = L.write(t)
        stored(t, e)
        assert witness.recap_line(e) == (f"unwitnessed: llmsnitch hook erroring at "
                                         f"{witness._hm(t0 + 3)} — llmsnitch witness {e[:8]}")
        L = Ledger()
        L.prompt(t0)
        L.turn(t0 + 3, hooked=False)
        nh = L.write(t)
        stored(t, nh)
        assert witness.recap_line(nh) == ("unwitnessed: no turn ended with the hook"
                                          f" — llmsnitch witness {nh[:8]}")
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_q1"); L.result(t0 + 2, "toolu_q1")
        L.turn(t0 + 3)
        q = L.write(t)
        stored(t, q, ["toolu_q1"], with_ids=False)
        assert witness.recap_line(q) is None, "not comparable and clean"
        g = str(uuid.uuid4())
        stored(t, g)
        assert witness.recap_line(g) is None, "no Ledger"
    w(go)


# --- routing -----------------------------------------------------------------

def _wrows(t):
    return [r for r in _rows(t) if r.get("category") == "unwitnessed_work"] \
        if (t / "notify").is_dir() else []


def test_route_pages_once_per_finding():
    def go(t):
        t0 = T0()
        nohook_session(t, t0)
        L = Ledger()
        L.prompt(t0 + 100)
        L.call(t0 + 101, "toolu_m1"); L.result(t0 + 102, "toolu_m1")
        L.call(t0 + 103, "toolu_m2"); L.result(t0 + 104, "toolu_m2")
        L.turn(t0 + 105)
        s = L.write(t)
        stored(t, s, ["toolu_zz"])
        rep = witness.collect()
        assert len(rep["findings"]) == 3, rep["findings"]
        assert witness.route(rep["findings"]) is True
        rows = _wrows(t)
        assert len(rows) == 3, rows
        assert all(r["surface"] == "hook-witness" for r in rows), rows
        assert {r["actor_bucket"] for r in rows} == {
            f"claude-code:{f['session_id'][:8]}" for f in rep["findings"]}, rows
        assert not any(r.get("record_only") for r in rows), rows
        assert any(s[:8] in r["subject"] and r["subject"].startswith("missed call")
                   for r in rows), rows
        assert witness.route(witness.collect()["findings"]) is True
        assert len(_wrows(t)) == 3, "rerun duplicated rows"
        buf = io.StringIO()
        assert witness.patrol(buf) == 1
        assert len(_wrows(t)) == 3, "patrol rerun duplicated rows"
        st = t / "store" / "witness-state.json"
        assert st.exists() and (st.stat().st_mode & 0o777) == 0o600
        routed = json.loads(st.read_text())["routed"]
        assert set(routed) == {f["key"] for f in rep["findings"]}, routed
    w(go)


def test_route_stretch_growth_is_record_only():
    def go(t):
        t0 = T0()
        nohook_session(t, t0)
        buf = io.StringIO()
        assert witness.patrol(buf) == 1, buf.getvalue()
        assert len(_wrows(t)) == 1
        nohook_session(t, t0 + 100)                        # the stretch grows
        witness.patrol(io.StringIO())
        rows = _wrows(t)
        assert len(rows) == 2 and rows[-1].get("record_only") is True, rows
        assert "2 session(s)" in rows[-1]["subject"], rows[-1]
        witness.patrol(io.StringIO())
        assert len(_wrows(t)) == 2, "same stretch size routes nothing"
        # an individual finding seen before is skipped even if detail changes
        assert witness.route([{"kind": "missed_call", "session_id": "abcdefgh-1",
                               "sessions": ["abcdefgh-1"], "cwd": "", "ts": t0, "away": False,
                               "key": "missed_call|abcdefgh-1|toolu_k",
                               "detail": {"tool": "Bash", "call_ts": t0,
                                          "tool_use_id": "toolu_k", "session_start": t0}}])
        assert len(_wrows(t)) == 3
        assert witness.route([]) is True
        # a corrupt state file is treated as empty, never a raise
        (t / "store" / "witness-state.json").write_text("{not json")
        assert witness.route(witness.collect()["findings"]) is True
    w(go)


# --- content never leaves the Ledger -----------------------------------------

def test_never_emits_ledger_content():
    def go(t):
        t0 = T0()
        sids = []
        L = Ledger()                                      # record stopped + away + mode
        L.prompt(t0)
        L.call(t0 + 1, "toolu_s1"); L.result(t0 + 2, "toolu_s1")
        L.turn(t0 + 3)
        L.mode(t0 + 4, "bypassPermissions")
        L.away(t0 + 5)
        L.call(t0 + 6, "toolu_s2"); L.result(t0 + 7, "toolu_s2")
        L.turn(t0 + 8, hooked=False)
        sids.append(L.write(t)); stored(t, sids[-1], ["toolu_s1"])
        L = Ledger()                                      # missed call, subagent, erroring
        L.prompt(t0 + 100)
        L.call(t0 + 101, "toolu_m1"); L.result(t0 + 102, "toolu_m1")
        L.call(t0 + 103, "toolu_m2", sub=True); L.result(t0 + 104, "toolu_m2", sub=True)
        L.turn(t0 + 105)
        L.prompt(t0 + 110)
        L.turn(t0 + 111, erroring=True)
        sids.append(L.write(t, raw_tail='{"type": "user", "message": "' + SECRETS[0]))
        stored(t, sids[-1], ["toolu_zz"])
        sids.append(nohook_session(t, t0 + 200))
        texts = []
        rep = witness.collect()
        assert set(kinds(rep)) == {"record_stopped", "missed_call", "hook_erroring",
                                   "no_hooks"}, kinds(rep)
        texts.append(json.dumps(rep))
        texts.append(cmd([])[1])
        texts += [witness.session_line(s) for s in sids]
        texts += [str(witness.recap_line(s)) for s in sids]
        buf = io.StringIO()
        assert witness.patrol(buf) == 1
        texts.append(buf.getvalue())
        texts.append(json.dumps(_wrows(t)))
        assert len(_wrows(t)) == len(rep["findings"]) == 5, (_wrows(t), rep["findings"])
        texts.append((t / "store" / "witness-state.json").read_text())
        blob = "\n".join(texts)
        for s in SECRETS:
            assert s not in blob, f"Ledger content leaked: {s}"
    w(go)


# --- edge cases ----------------------------------------------------------------

def test_garbage_lines_and_missing_timestamps_tolerated():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_g1"); L.result(t0 + 2, "toolu_g1")
        L.turn(t0 + 3)
        L.lines.append({"type": "system", "subtype": "stop_hook_summary",
                        "hookInfos": "not-a-list", "hookErrors": {"x": 1}})
        L.lines.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_g2", "name": {"x": 1}}, "junk", 7]}})
        L.lines.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_g2"}]}})
        s = L.write(t, raw_tail="[1, 2]\nnot json at all\n{\"type\": \"sys")
        stored(t, s, ["toolu_g1"])
        proj = next((t / "claude" / "projects").iterdir())
        (proj / "stray.txt").write_text("x")
        (proj / "empty.jsonl").write_text("")
        rep = witness.collect()
        assert rep["error"] is None, rep
        assert rep["turns"] == 2 + 0, rep            # empty.jsonl has no turns
        assert rep["sessions"] == 2, rep
        assert kinds(rep) == ["record_stopped"], rep["findings"]
        assert witness.session_line(s).startswith("witness   1/2 turns with the hook")
        assert witness.session_line("../../etc") == "witness   Ledger gone (older than ~30 days)"
    w(go)


def test_hostile_ledger_metadata_is_neutralised():
    def go(t):
        t0 = T0()
        L = Ledger(cwd="/Users/x/\x1b]0;pwned\x07Repos")
        L.prompt(t0)
        L.turn(t0 + 1, hooked=False)
        a = L.write(t)
        proj = next((t / "claude" / "projects").iterdir())
        (proj / "bad\x1bname.jsonl").write_text((proj / f"{a}.jsonl").read_text())
        (proj / "..jsonl").write_text("")
        rep = witness.collect()
        assert rep["sessions"] == 1, rep            # odd stems are not Ledger parents
        rc, out = cmd([])
        assert rc == 1 and "\x1b" not in out and "\x07" not in out, repr(out)
        assert "pwned" in out, "cleaned, not dropped"
        # timestamps with 1- or 6-digit fractions parse; absurd ones are ignored
        assert witness._iso("2026-10-23T10:00:00.5Z") == witness._iso("2026-10-23T10:00:00.500Z")
        assert witness._iso("2026-10-23T10:00:00.123456Z") is not None
        assert witness._iso("2026-10-23T10:00:00Z") is not None
        assert witness._iso("x" * 100) is None and witness._iso(17) is None
    w(go)


def test_stored_session_without_a_turn_end_is_not_judged():
    def go(t):
        t0 = T0()
        L = Ledger()                                       # first turn still running
        L.prompt(t0)
        L.call(t0 + 1, "toolu_f1"); L.result(t0 + 2, "toolu_f1")
        s = L.write(t)
        stored(t, s, ["toolu_f1"])
        rep = witness.collect()
        assert rep["findings"] == [] and rep["turns"] == 0, rep
        assert witness.recap_line(s) is None
        assert witness.session_line(s) == "witness   0/0 turns with the hook · 0/0 calls hooked", \
            witness.session_line(s)
    w(go)


def test_recursion_line_does_not_hide_session():
    def go(t):
        deep = "[" * 200_000
        try:
            json.loads(deep)
            raise AssertionError("fixture must trip the decoder")
        except RecursionError:
            pass
        except ValueError:
            pass   # some decoders reject before recursing; the line is still skipped
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, "toolu_r1"); L.result(t0 + 2, "toolu_r1")
        L.turn(t0 + 3, hooked=False)
        a = L.write(t, raw_tail=deep + "\n")
        # the poison line sits in the middle of the file, not just the tail
        p = next((t / "claude" / "projects").rglob(f"{a}.jsonl"))
        lines = p.read_text().splitlines()
        p.write_text("\n".join(lines[:2] + [deep] + lines[2:]) + "\n")
        rep = witness.collect()
        assert rep["error"] is None and rep["unreadable"] == [], rep
        assert rep["sessions"] == 1 and rep["turns"] == 1, rep
        assert kinds(rep) == ["no_hooks"] and rep["findings"][0]["sessions"] == [a], rep
        rc, out = cmd([])
        assert rc == 1 and "0 session(s)" not in out, out
        # a session whose analysis still fails is listed, never dropped
        real = witness._read

        def boom(path, parent, calls, results):
            if a in str(path):
                raise RecursionError("simulated")
            return real(path, parent, calls, results)
        witness._read = boom
        try:
            rep = witness.collect()
            assert rep["unreadable"] == [a] and rep["sessions"] == 1, rep
            assert rep["findings"] == [], rep
            rc, out = cmd([])
            assert rc == 2, out
            assert "  unreadable: 1 session(s)\n" in out, out
            clean_session(t, t0 + 500)
            nohook_session(t, t0 + 900)
            rc, out = cmd([])
            assert rc == 1 and "unreadable: 1 session(s)" in out, out
            assert witness.collect()["sessions"] == 3
        finally:
            witness._read = real
    w(go)


def test_erroring_turn_calls_not_missed():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        for k in range(4):
            L.call(t0 + 1 + k, f"toolu_q{k}"); L.result(t0 + 1.5 + k, f"toolu_q{k}")
        L.turn(t0 + 10, erroring=True)                 # hook ran but errored
        L.prompt(t0 + 20)
        L.call(t0 + 21, "toolu_q9"); L.result(t0 + 22, "toolu_q9")
        L.turn(t0 + 23)                                # a healthy witnessed turn
        s = L.write(t)
        stored(t, s, ["toolu_other"])
        rep = witness.collect()
        assert sorted(kinds(rep)) == ["hook_erroring", "missed_call"], rep["findings"]
        missed = [f for f in rep["findings"] if f["kind"] == "missed_call"]
        assert [m["detail"]["tool_use_id"] for m in missed] == ["toolu_q9"], missed
        assert rep["calls"] == 1, rep
        # an erroring turn still counts as witnessed for record_stopped
        assert not any(f["kind"] == "record_stopped" for f in rep["findings"])
    w(go)


def test_erroring_session_is_not_no_hooks():
    def go(t):
        t0 = T0()
        L = Ledger()                                   # unstored, hook ran and errored
        L.prompt(t0)
        L.call(t0 + 1, "toolu_h1"); L.result(t0 + 2, "toolu_h1")
        L.turn(t0 + 3, erroring=True)
        a = L.write(t)
        L = Ledger()                                   # stored, error named only in hookErrors
        L.prompt(t0 + 100)
        L.turn(t0 + 101, hooked=False, erroring=True)
        b = L.write(t)
        stored(t, b)
        rep = witness.collect()
        assert kinds(rep) == ["hook_erroring"], rep["findings"]
        assert rep["findings"][0]["sessions"] == [a, b], rep["findings"]
        assert witness.recap_line(b).startswith("unwitnessed: llmsnitch hook erroring at")
    w(go)


def test_stretch_survives_window_ageing():
    def go(t):
        t0 = T0()
        a = nohook_session(t, t0)
        nohook_session(t, t0 + 100)
        assert witness.patrol(io.StringIO()) == 1
        assert len(_wrows(t)) == 1
        # the stretch's first session ages out of the 7d window
        p = next((t / "claude" / "projects").rglob(f"{a}.jsonl"))
        old = time.time() - 8 * 86400
        os.utime(p, (old, old))
        rep = witness.collect(since_ts=time.time() - 7 * 86400)
        assert len(rep["findings"]) == 1 and a not in rep["findings"][0]["sessions"], rep
        assert witness.patrol(io.StringIO()) == 1
        assert len(_wrows(t)) == 1, ("aged stretch re-paged", _wrows(t))
        # it grows: one record_only row, no new page
        nohook_session(t, t0 + 200)
        witness.patrol(io.StringIO())
        rows = _wrows(t)
        assert len(rows) == 2 and rows[-1].get("record_only") is True, rows
        witness.patrol(io.StringIO())
        assert len(_wrows(t)) == 2
        state = json.loads((t / "store" / "witness-state.json").read_text())
        assert state["stretches"][f"no_hooks|{a}"][0] == a and \
            len(state["stretches"][f"no_hooks|{a}"]) == 3, state
        # a disjoint later stretch of the same kind is new and pages
        clean_session(t, t0 + 300)
        nohook_session(t, t0 + 400)
        witness.patrol(io.StringIO())
        rows = _wrows(t)
        assert len(rows) == 3 and not rows[-1].get("record_only"), rows
    w(go)


def test_two_record_stopped_gaps():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)
        L.turn(t0 + 1)                                  # W
        L.turn(t0 + 2, hooked=False)                    # U  (gap 1: 1 turn)
        L.turn(t0 + 3)                                  # W
        L.turn(t0 + 4, hooked=False)                    # U  (gap 2: 2 turns)
        L.turn(t0 + 5, hooked=False)                    # U
        s = L.write(t)
        stored(t, s)
        rep = witness.collect()
        rs = [f for f in rep["findings"] if f["kind"] == "record_stopped"]
        assert len(rs) == 2 and kinds(rep) == ["record_stopped", "record_stopped"], rep
        assert [(f["detail"]["last_ts"], f["detail"]["first_ts"], f["detail"]["turns_after"])
                for f in rs] == [(t0 + 1, t0 + 2, 1), (t0 + 3, t0 + 4, 2)], rs
        assert [f["key"] for f in rs] == [f"record_stopped|{s}|{t0 + 1}",
                                          f"record_stopped|{s}|{t0 + 3}"], rs
        assert witness.recap_line(s).startswith(
            f"unwitnessed: record stopped at {witness._hm(t0 + 1)}, 1 turns after"), \
            witness.recap_line(s)
        assert witness.route(rep["findings"]) and len(_wrows(t)) == 2
    w(go)


def test_never_judged_session_keeps_stretch():
    def go(t):
        t0 = T0()
        a = nohook_session(t, t0)
        L = Ledger()                                    # only a prompt: never judged
        L.prompt(t0 + 50)
        L.write(t)
        L = Ledger()                                    # stored, first turn still running
        L.prompt(t0 + 60)
        L.call(t0 + 61, "toolu_j1"); L.result(t0 + 62, "toolu_j1")
        j = L.write(t)
        stored(t, j, ["toolu_j1"])
        b = nohook_session(t, t0 + 100)
        rep = witness.collect()
        assert rep["sessions"] == 4, rep
        assert [f["sessions"] for f in rep["findings"]] == [[a, b]], rep["findings"]
        clean_session(t, t0 + 70)                       # a judged clean session does split
        rep = witness.collect()
        assert [f["sessions"] for f in rep["findings"]] == [[a], [b]], rep["findings"]
    w(go)


def test_witness_id_ledger_gone():
    def go(t):
        g = str(uuid.uuid4())
        stored(t, g, ["toolu_g1"])
        (t / "claude" / "projects").mkdir(parents=True)
        rc, out = cmd([g[:8]])
        assert rc == 0, out
        assert out == f"[OK] Ledger gone for {g[:8]} (older than ~30 days)\n", out
        g2 = str(uuid.uuid4())
        stored(t, g2)
        rc, out = cmd([g, g2])
        assert rc == 0 and out.count("[OK] Ledger gone for ") == 2, out
        # mixed: the live one is judged, the gone one is still named
        live = nohook_session(t, T0())
        stored(t, live)
        rc, out = cmd([g[:8], live[:8]])
        assert rc == 1 and "1 Claude Code session(s)" in out, out
        assert f"Ledger gone for {g[:8]}" in out, out
    w(go)


def test_resumed_session_spanning_reinstall_checks_only_id_era():
    def go(t):
        t0 = T0()
        L = Ledger()
        L.prompt(t0)                                       # before the reinstall
        L.call(t0 + 1, "toolu_pre1"); L.result(t0 + 2, "toolu_pre1")
        L.call(t0 + 3, "toolu_pre2", name="Edit"); L.result(t0 + 4, "toolu_pre2")
        L.turn(t0 + 5)
        L.prompt(t0 + 100)                                 # resumed after it
        L.call(t0 + 101, "toolu_post1"); L.result(t0 + 102, "toolu_post1")
        L.call(t0 + 103, "toolu_post2", name="Write"); L.result(t0 + 104, "toolu_post2")
        L.call(t0 + 105, "toolu_post3", sub=True); L.result(t0 + 106, "toolu_post3", sub=True)
        L.turn(t0 + 107)
        s = L.write(t)
        d = t / "store" / "sessions" / s
        d.mkdir(parents=True)
        rows = [{"ts": t0 + 1, "event": "PreToolUse", "tool": "Bash"},     # id-less
                {"ts": t0 + 3, "event": "PreToolUse", "tool": "Edit"},     # id-less
                {"ts": t0 + 5, "event": "Stop"},
                {"ts": t0 + 101, "event": "PreToolUse", "tool": "Bash",
                 "tool_use_id": "toolu_post1"},
                {"ts": t0 + 105, "event": "PreToolUse", "tool": "Bash",
                 "tool_use_id": "toolu_post3"},
                {"ts": t0 + 107, "event": "Stop"}]                      # post2 never hooked
        (d / "events.ndjson").write_text("".join(json.dumps(r) + "\n" for r in rows))
        rep = witness.collect()
        assert rep["not_comparable"] == [], rep
        assert kinds(rep) == ["missed_call"], rep["findings"]
        f = rep["findings"][0]
        assert f["detail"]["tool_use_id"] == "toolu_post2" and f["detail"]["tool"] == "Write", f
        assert rep["calls"] == 3, rep
        assert witness.session_line(s) == ("witness   2/2 turns with the hook · "
                                           "2/3 calls hooked (2 before ids)"), \
            witness.session_line(s)
        assert witness.recap_line(s) == f"unwitnessed: 1 missed call(s) — llmsnitch witness {s[:8]}"
        rc, out = cmd([s[:8]])
        assert rc == 1 and out.count("missed call") == 1 and "Edit" not in out, out

        # ids that match no Ledger call: the era opens at the first id row
        L = Ledger()
        L.prompt(t0 + 200)
        L.call(t0 + 201, "toolu_late1"); L.result(t0 + 202, "toolu_late1")
        L.turn(t0 + 203)
        late = L.write(t)
        d = t / "store" / "sessions" / late
        d.mkdir(parents=True)
        (d / "events.ndjson").write_text(json.dumps(
            {"ts": t0 + 900, "event": "PreToolUse", "tool_use_id": "toolu_elsewhere"}) + "\n")
        rep = witness.collect(ids=[late])
        assert rep["findings"] == [] and rep["calls"] == 0, rep
        assert witness.session_line(late).endswith("0/0 calls hooked (1 before ids)"), \
            witness.session_line(late)
    w(go)


def test_long_tool_use_id_capped_in_keys():
    def go(t):
        t0 = T0()
        long_id = "toolu_" + "x" * 500
        L = Ledger()
        L.prompt(t0)
        L.call(t0 + 1, long_id); L.result(t0 + 2, long_id)
        L.turn(t0 + 3)
        s = L.write(t)
        stored(t, s, ["toolu_other"])
        rep = witness.collect()
        f = rep["findings"][0]
        assert f["kind"] == "missed_call" and f["detail"]["tool_use_id"] == long_id[:100], f
        assert f["key"] == f"missed_call|{s}|{long_id[:100]}", f
        witness.route(rep["findings"])
        assert "x" * 101 not in (t / "store" / "witness-state.json").read_text()
    w(go)


def test_window_uses_ledger_mtime():
    def go(t):
        a = nohook_session(t, T0())
        p = next((t / "claude" / "projects").rglob(f"{a}.jsonl"))
        old = time.time() - 10 * 86400
        os.utime(p, (old, old))
        rep = witness.collect(since_ts=time.time() - 7 * 86400)
        assert rep["sessions"] == 0 and rep["findings"] == [], rep
        assert witness.collect()["sessions"] == 1
        assert witness.collect(ids=[a])["sessions"] == 1
        assert witness.collect(ids=["nope"])["sessions"] == 0
        assert cmd([a[:8]])[0] == 1, "named ids ignore the default window"
        assert cmd(["--since", "7d", a[:8]])[0] == 0
    w(go)


if __name__ == "__main__":
    sys.exit(run(globals()))
