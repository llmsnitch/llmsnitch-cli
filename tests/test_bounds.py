#!/usr/bin/env python3
"""Plan 019: every verdict states its bounds. Stdlib only, no network.

Run: python3 tests/test_bounds.py
"""

import contextlib
import io
import json
import re
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from tests._seams import run  # noqa: E402
from tests.test_depaudit import _with_tmp as _with_depaudit_store  # noqa: E402
from tests.test_depaudit import _write_bulletin  # noqa: E402
from tests.test_llmsnitch import (_CALLS_SID, _CODEX_SID, _payload,  # noqa: E402
                                  _with_codex_calls, _with_codex_fixture,
                                  _with_tmp_store)

_BUILD = re.compile(r"build [0-9a-f]{12}\b")


def _pkg(parent, name, files):
    d = Path(parent) / name
    for rel, data in files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return d


def test_version_shows_build():
    from llmsnitch import cli
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert cli.main(["--version"]) == 0
        assert cli.main(["version"]) == 0
    lines = buf.getvalue().splitlines()
    assert len(lines) == 2 and lines[0] == lines[1], lines
    assert re.fullmatch(r"llmsnitch 0\.1\.0 \(build [0-9a-f]{12}\)", lines[0]), lines[0]


def test_build_tracks_source_bytes():
    import llmsnitch
    with tempfile.TemporaryDirectory() as td:
        files = {"a.py": b"x = 1\n", "sub/b.py": b"y = 2\n"}
        one = _pkg(Path(td) / "one", "pkg", files)
        same = _pkg(Path(td) / "same", "pkg", files)
        flip = _pkg(Path(td) / "flip", "pkg", dict(files, **{"sub/b.py": b"y = 3\n"}))
        renamed = _pkg(Path(td) / "renamed", "pkg", {"a.py": b"x = 1\n", "sub/c.py": b"y = 2\n"})
        _pkg(Path(td) / "one", "pkg", {"__pycache__/a.cpython-39.pyc": b"junk"})
        b = llmsnitch.build_id([one])
        assert re.fullmatch(r"[0-9a-f]{12}", b), b
        assert llmsnitch.build_id([same]) == b, "identical source, same build"
        assert llmsnitch.build_id([flip]) != b, "one byte differs"
        assert llmsnitch.build_id([renamed]) != b, "a path is hashed, not just bytes"


@contextlib.contextmanager
def _running(build):
    """Pretend the process runs `build` (a str, or a callable that raises)."""
    import llmsnitch
    old = llmsnitch.build_id
    llmsnitch.build_id = build if callable(build) else (lambda roots=None: build)
    try:
        yield
    finally:
        llmsnitch.build_id = old


def _stop(sid="s1"):
    from llmsnitch import hook
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = hook.handle("Stop", _payload("Stop", sid=sid, cwd="/tmp/p"))
    assert rc == 0 and buf.getvalue() == ""


def _meta(t, sid="s1"):
    return json.loads((t / "sessions" / sid / "meta.json").read_text())


def _show(sid="s1"):
    from llmsnitch import cli
    buf = io.StringIO()
    assert cli.cmd_show(sid, buf) == 0
    return buf.getvalue()


def test_stop_records_build_once_per_run():
    def body(t):
        with _running("aaaaaaaaaaaa"):
            _stop()
            _stop()
        assert _meta(t)["builds"] == ["aaaaaaaaaaaa"], "same build must not repeat"
        assert "build     aaaaaaaaaaaa\n" in _show()
    _with_tmp_store(body)


def test_stops_under_two_builds_list_both_in_order():
    def body(t):
        with _running("aaaaaaaaaaaa"):
            _stop()
        with _running("bbbbbbbbbbbb"):
            _stop()
        assert _meta(t)["builds"] == ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]
        assert "build     aaaaaaaaaaaa, bbbbbbbbbbbb\n" in _show()
    _with_tmp_store(body)


def test_session_without_stop_shows_build_not_recorded():
    from llmsnitch import hook
    def body(t):
        hook.handle("PreToolUse", _payload("PreToolUse", tool_name="Bash",
                                           tool_input={"command": "ls"}))
        assert "build     not recorded\n" in _show()
    _with_tmp_store(body)


def test_non_stop_events_never_compute_a_build():
    from llmsnitch import hook
    calls = []
    def spy(roots=None):
        calls.append(1)
        return "cccccccccccc"
    def body(t):
        with _running(spy):
            for ev in ("PreToolUse", "PostToolUse", "PostToolUseFailure",
                       "PermissionDenied", "SubagentStop"):
                hook.handle(ev, _payload(ev, tool_name="Bash", tool_input={},
                                         tool_response={}, error="e",
                                         reason="r"))
        assert calls == [], "only Stop may compute the build"
        assert "builds" not in store_meta(t)
    def store_meta(t):
        p = t / "sessions" / "s1" / "meta.json"
        return json.loads(p.read_text()) if p.exists() else {}
    _with_tmp_store(body)


def test_build_failure_in_hook_is_swallowed():
    def boom(roots=None):
        raise OSError("package unreadable")
    def body(t):
        with _running("aaaaaaaaaaaa"):
            _stop()
        with _running(boom):
            _stop()                  # rc 0, silent, field left as it was
        m = _meta(t)
        assert m["builds"] == ["aaaaaaaaaaaa"] and m["ended_at"]
    _with_tmp_store(body)


def test_codex_ingest_stamps_builds():
    from llmsnitch import ingest
    def body(t, fx):
        with _running("aaaaaaaaaaaa"):
            ingest.sweep()
        assert _meta(t, _CODEX_SID)["builds"] == ["aaaaaaaaaaaa"]
        fx.write_text(fx.read_text() + "\n")   # changed file: re-ingested
        with _running("bbbbbbbbbbbb"):
            ingest.sweep()
        assert _meta(t, _CODEX_SID)["builds"] == ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]
        assert "build     aaaaaaaaaaaa, bbbbbbbbbbbb\n" in _show(_CODEX_SID)
    _with_codex_fixture(body)


def _scan(t, *argv):
    from llmsnitch import scan
    proj = t / "proj"
    proj.mkdir(exist_ok=True)
    (proj / "CLAUDE.md").write_text("# notes\n")
    buf = io.StringIO()
    rc = scan.cmd_scan([str(proj), *argv], buf)
    return rc, buf.getvalue()


def test_scan_states_its_build_and_report_shows_the_stored_one():
    from llmsnitch import scan
    def body(t):
        with _running("aaaaaaaaaaaa"):
            rc, text = _scan(t)
        assert rc == 0 and "build aaaaaaaaaaaa" in text.splitlines()[0], text
        with _running("zzzzzzzzzzzz"):          # the reader is a different build
            buf = io.StringIO()
            assert scan.cmd_scan(["--report"], buf) == 0
        assert "build aaaaaaaaaaaa" in buf.getvalue(), buf.getvalue()
        assert "zzzzzzzzzzzz" not in buf.getvalue()
        mp = next((t / "scans").glob("*/meta.json"))
        meta = json.loads(mp.read_text())
        assert meta["build"] == "aaaaaaaaaaaa"
        del meta["build"]
        mp.write_text(json.dumps(meta))
        with _running("zzzzzzzzzzzz"):
            buf = io.StringIO()
            assert scan.cmd_scan(["--report"], buf) == 0
        assert "build not recorded" in buf.getvalue(), buf.getvalue()
        assert "zzzzzzzzzzzz" not in buf.getvalue()
    _with_tmp_store(body)


def test_scan_json_meta_carries_build():
    def body(t):
        with _running("aaaaaaaaaaaa"):
            rc, text = _scan(t, "--format", "json")
        assert rc == 0 and json.loads(text)["meta"]["build"] == "aaaaaaaaaaaa"
    _with_tmp_store(body)


def test_depaudit_states_its_build_in_text_and_json():
    from llmsnitch import depaudit
    def body(t, delivered, errors):
        _write_bulletin(t, [])
        with _running("aaaaaaaaaaaa"):
            out = io.StringIO()
            assert depaudit.cmd_depaudit([], out) == 0
            assert "build aaaaaaaaaaaa" in out.getvalue().splitlines()[0], out.getvalue()
            out = io.StringIO()
            assert depaudit.cmd_depaudit(["--format", "json"], out) == 0
        assert json.loads(out.getvalue())["meta"]["build"] == "aaaaaaaaaaaa"
    _with_depaudit_store(body)


# --- slice B: verdict headers, capture start dates, not observed -------------

_T0 = 1_760_000_000.0     # fixed epoch for seeded rows
_DAY = 86400.0


def _seed(sid, rows, base=_T0, **meta):
    """Write rows (event, offset-seconds-from-base, extra) with explicit ts."""
    from llmsnitch import store
    for event, off, extra in rows:
        store.append_event(sid, dict({"ts": base + off, "event": event}, **extra))
    if meta:
        store.write_meta(sid, meta)


def _calls(n, off=0.0):
    return [("PostToolUse", off + i, {"tool": "Bash", "error": False}) for i in range(n)]


def _check(cfg=None):
    from llmsnitch import gate
    buf = io.StringIO()
    rc = gate.cmd_check(dict(gate.DEFAULTS, **(cfg or {})), buf, settings_path="/nonexistent")
    return rc, buf.getvalue()


def test_check_states_build_and_denominators():
    def body(t):
        _seed("s1", _calls(3))
        _seed("s2", _calls(4, 100))
        with _running("aaaaaaaaaaaa"):
            rc, text = _check({"range": "all"})
        assert rc == 0
        assert "2 session(s), 7 tool call(s), build aaaaaaaaaaaa" in text, text
    _with_tmp_store(body)


def _date(off):
    from datetime import datetime
    return datetime.fromtimestamp(_T0 + off).strftime("%Y-%m-%d")


def _failure(off):
    return ("PostToolUseFailure", off, {"tool": "Bash", "error": True})


def test_check_failures_partial_when_window_starts_before_first_failure():
    def body(t):
        _seed("s1", _calls(2))
        _seed("s2", _calls(2, 5 * _DAY) + [_failure(5 * _DAY + 10)])
        rc, text = _check({"range": "all", "max_tool_fail_rate": 100.0, "health_floor": 0})
        assert rc == 0
        want = f"partial — no failures recorded before {_date(5 * _DAY + 10)}\n"
        assert want in text, text
    _with_tmp_store(body)


def test_check_no_failures_line_when_window_is_after_first_failure():
    def body(t):
        _seed("s1", _calls(1) + [_failure(5)])
        _seed("s2", _calls(2, 5 * _DAY))
        rc, text = _check({"range": "latest"})   # judges s2 only, which starts later
        assert rc == 0
        assert "failures" not in text, text
    _with_tmp_store(body)


def test_first_failure_date_survives_a_long_running_older_session():
    def body(t):
        late = 9 * _DAY     # s1 starts first but records every capture kind late
        _seed("s1", _calls(2) + [_failure(late), ("PermissionDenied", late, {}),
                                 ("PreToolUse", late, {"tool": "Bash", "tool_use_id": "t1"})])
        _seed("s2", _calls(2, 3 * _DAY) + [_failure(4 * _DAY)])
        _seed("s3", _calls(2, 10 * _DAY))
        rc, text = _check({"range": "all", "max_tool_fail_rate": 100.0, "health_floor": 0})
        assert rc == 0
        assert f"partial — no failures recorded before {_date(4 * _DAY)}\n" in text, text
    _with_tmp_store(body)


def test_check_failures_never_captured():
    def body(t):
        _seed("s1", _calls(2))
        rc, text = _check()
        assert rc == 0
        assert "partial — no failures recorded\n" in text, text
    _with_tmp_store(body)


def test_check_zero_calls_prints_partial_and_still_passes():
    def body(t):
        _seed("s1", [("Stop", 0, {})])
        rc, text = _check()
        assert rc == 0
        assert "partial — no tool calls judged\n" in text, text
    _with_tmp_store(body)


def _list():
    from llmsnitch import cli
    buf = io.StringIO()
    assert cli.cmd_list(buf) == 0
    return buf.getvalue()


def _row(text, sid):
    return next(l for l in text.splitlines() if l.startswith(sid[:8]))


def test_not_observed_errors_in_show_list_and_check_then_lifts():
    def body(t):
        _seed("codex-a", [("session_start", 0, {})], harness="codex",
              error_count=0, started_at=_T0)
        show = _show("codex-a")
        assert "errors not observed" in show and "0 errors" not in show, show
        assert _row(_list(), "codex-a").split()[5] == "-", _list()   # ERR column
        _rc, text = _check({"range": "all"})
        assert "partial — errors not observed for codex" in text, text
        # one codex session with an error lifts the label everywhere
        _seed("codex-b", [("session_start", 5, {})], harness="codex",
              error_count=1, started_at=_T0 + 5)
        assert "errors not observed" not in _show("codex-a"), _show("codex-a")
        assert _row(_list(), "codex-a").split()[5] == "0", _list()
        assert "errors not observed" not in _check({"range": "all"})[1]
    _with_tmp_store(body)


def _rules(*argv):
    from llmsnitch import rules
    buf = io.StringIO()
    rc = rules.cmd_rules(list(argv), buf, config_path="/nonexistent")
    return rc, buf.getvalue()


def _pre(off, tid="t1"):
    from llmsnitch import hook
    # a row the current hook writes: marked as recorded under plan 021
    extra = {"tool": "Bash", "input": {"command": "ls"}, "bound": hook._MAX_STR}
    if tid:
        extra["tool_use_id"] = tid
    return ("PreToolUse", off, extra)


def test_rules_states_build_and_denominators():
    import time
    def body(t):
        now = time.time()
        _seed("s1", [_pre(-60, "a"), _pre(-50, "b")], base=now)
        _seed("s2", [_pre(-40, "c")], base=now)
        _seed("s3", [_pre(-9 * _DAY, "d")], base=now)    # outside the 7d window
        with _running("aaaaaaaaaaaa"):
            rc, text = _rules()
        assert rc == 0
        assert "audited 2 session(s), 3 tool call(s), build aaaaaaaaaaaa" in text, text
    _with_tmp_store(body)


def test_rules_never_captured_kinds():
    import time
    def body(t):
        _seed("s1", [_pre(-5, tid=None)], base=time.time())
        _rc, text = _rules()
        for label in ("call ids", "failures", "permission denials"):
            assert f"partial — no {label} recorded\n" in text, text
    _with_tmp_store(body)


def test_witness_states_its_build_on_clean_and_breach():
    from tests import test_witness as tw
    def clean(t):
        tw.clean_session(t, tw.T0())
        with _running("aaaaaaaaaaaa"):
            rc, out = tw.cmd([])
        assert rc == 0 and out.startswith("[OK] 1 session(s) witnessed: 2 turns, 2 calls"), out
        assert out.splitlines()[0].endswith(", build aaaaaaaaaaaa"), out
    def breach(t):
        tw.nohook_session(t, tw.T0())
        with _running("aaaaaaaaaaaa"):
            rc, out = tw.cmd([])
        assert rc == 1, out
        first = out.splitlines()[0]
        assert first.startswith("[BREACH]") and first.endswith(", build aaaaaaaaaaaa"), out
    tw.w(clean)
    tw.w(breach)


def test_list_and_show_say_first_event():
    def body(t):
        _seed("s1", _calls(1))
        assert "FIRST EVENT" in _list() and "STARTED" not in _list(), _list()
        assert "first event " in _show("s1") and "started" not in _show("s1"), _show("s1")
    _with_tmp_store(body)


def test_codex_partial_note_states_errors_not_derived_from_ledger():
    from llmsnitch import ingest
    def body(t, fx):
        ingest.sweep()
        note = _meta(t, _CODEX_SID)["signals_partial"]
        assert note == ("no tool calls found in this codex Ledger file; "
                        "tool errors not derived"), note
        assert "health    partial — " + note in _show(_CODEX_SID)
    _with_codex_fixture(body)


def test_codex_partial_note_dropped_when_calls_recorded():
    from llmsnitch import ingest
    def body(t, path):
        ingest.sweep()
        assert _meta(t, _CALLS_SID)["signals_partial"] is None
        assert "health    partial" not in _show(_CALLS_SID), _show(_CALLS_SID)
        assert "health: partial" not in _check({"range": "all"})[1]
    _with_codex_calls(body)


def test_codex_failed_outcome_lifts_errors_not_observed():
    from llmsnitch import ingest
    def body(t, path):
        ingest.sweep()
        show = _show(_CALLS_SID)
        assert "2 errors" in show and "errors not observed" not in show, show
        text = _check({"range": "all"})[1]
        assert "partial — errors not observed for codex" not in text, text
    _with_codex_calls(body)


def test_codex_calls_do_not_move_capture_starts():
    from llmsnitch import ingest, store
    def body(t, path):
        ingest.sweep()
        assert store.capture_starts() == {}
    _with_codex_calls(body)


def test_json_meta_carries_partial_list():
    from llmsnitch import depaudit
    from llmsnitch import scan
    def scan_body(t):
        rc, text = _scan(t, "--format", "json")
        assert json.loads(text)["meta"]["partial"] == [], text
        real = scan._route_to_notifier
        scan._route_to_notifier = lambda findings: False
        try:
            rc, text = _scan(t, "--format", "json")
        finally:
            scan._route_to_notifier = real
        assert json.loads(text)["meta"]["partial"] == [
            "notify layer unavailable — findings ledgered here only"], text
    def dep_body(t, delivered, errors):
        _write_bulletin(t, [])
        out = io.StringIO()
        assert depaudit.cmd_depaudit(["--format", "json"], out) == 0
        assert json.loads(out.getvalue())["meta"]["partial"] == []
        real = depaudit._route_to_notifier
        depaudit._route_to_notifier = lambda findings: False
        try:
            out = io.StringIO()
            depaudit.cmd_depaudit(["--format", "json"], out)
        finally:
            depaudit._route_to_notifier = real
        assert json.loads(out.getvalue())["meta"]["partial"] == [
            "notify layer unavailable — findings shown here only"], out.getvalue()
    _with_tmp_store(scan_body)
    _with_depaudit_store(dep_body)


# --- slice C: patrol self-report ---------------------------------------------

@contextlib.contextmanager
def _passes(dep=0, witness=0, rules=0):
    """Pin the three non-scan passes so the Patrol's exit code is chosen."""
    from llmsnitch import bulletin, depaudit, rules as rules_mod, witness as wit
    saved = (bulletin.needs_refresh, depaudit.cmd_depaudit, wit.patrol,
             rules_mod.patrol)
    bulletin.needs_refresh = lambda: False
    depaudit.cmd_depaudit = lambda argv, out: dep
    wit.patrol = lambda out: witness
    rules_mod.patrol = lambda out: rules
    try:
        yield
    finally:
        (bulletin.needs_refresh, depaudit.cmd_depaudit, wit.patrol,
         rules_mod.patrol) = saved


def _breaching_proj(t):
    cdir = t / "proj" / ".claude"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "settings.json").write_text(json.dumps({
        "permissions": {"allow": ["Bash(*)"],
                        "defaultMode": "bypassPermissions"}}))


def _last_scan_meta(t):
    mp = sorted((t / "scans").glob("*/meta.json"))[-1]
    return mp, json.loads(mp.read_text())


def test_patrol_closing_line_and_stored_patrol_object():
    def body(t):
        with _running("aaaaaaaaaaaa"), _passes():
            rc, text = _scan(t, "--patrol")
        assert rc == 0
        assert text.splitlines()[-1] == (
            "patrol: build aaaaaaaaaaaa, scan=0 depaudit=0 witness=0 "
            "rules=0 check=0, exit 0"), text
        mp, meta = _last_scan_meta(t)
        assert meta["patrol"] == {
            "passes": {"scan": 0, "depaudit": 0, "witness": 0, "rules": 0,
                       "check": 0},
            "exit": 0}, meta
        assert meta["build"] == "aaaaaaaaaaaa"
        assert (mp.stat().st_mode & 0o777) == 0o600
    _with_tmp_store(body)


def test_patrol_line_exit_equals_return_value_in_a_breaching_run():
    def body(t):
        _breaching_proj(t)
        with _running("aaaaaaaaaaaa"), _passes(dep=2, witness=0, rules=0):
            rc, text = _scan(t, "--patrol")
        assert rc == 1, text
        assert text.splitlines()[-1] == (
            "patrol: build aaaaaaaaaaaa, scan=1 depaudit=2 witness=0 "
            "rules=0 check=0, exit 1"), text
        mp, meta = _last_scan_meta(t)
        assert meta["patrol"] == {
            "passes": {"scan": 1, "depaudit": 2, "witness": 0, "rules": 0,
                       "check": 0},
            "exit": 1}, meta
        assert (mp.stat().st_mode & 0o777) == 0o600
    _with_tmp_store(body)


def test_non_patrol_scan_has_no_closing_line_or_patrol_object():
    def body(t):
        with _running("aaaaaaaaaaaa"):
            rc, text = _scan(t)
        assert "patrol:" not in text, text
        assert "patrol" not in _last_scan_meta(t)[1]
    _with_tmp_store(body)


def test_patrol_json_mode_prints_no_closing_line_but_stores_the_object():
    def body(t):
        with _running("aaaaaaaaaaaa"), _passes():
            rc, text = _scan(t, "--patrol", "--format", "json")
        assert "patrol:" not in text, text
        assert _last_scan_meta(t)[1]["patrol"]["exit"] == rc == 0
    _with_tmp_store(body)


# --- gate fixes round 1 -------------------------------------------------------

@contextlib.contextmanager
def _unbuildable():
    """The process's package holds a dangling symlink, so its build cannot be
    computed; the real build_id runs against that package."""
    import llmsnitch
    real = llmsnitch.build_id
    with tempfile.TemporaryDirectory() as td:
        brk = _pkg(td, "brk", {"a.py": b"x = 1\n"})
        (brk / "dangling.py").symlink_to("/nonexistent/target")
        llmsnitch.build_id = lambda roots=None: real([brk])
        try:
            yield
        finally:
            llmsnitch.build_id = real


def test_build_id_is_unknown_when_a_package_file_is_unreadable():
    import llmsnitch
    with tempfile.TemporaryDirectory() as td:
        brk = _pkg(td, "brk", {"a.py": b"x = 1\n"})
        (brk / "dangling.py").symlink_to("/nonexistent/target")
        assert llmsnitch.build_id([brk]) == "unknown"


def test_build_id_is_unknown_when_a_package_root_is_missing():
    import llmsnitch
    with tempfile.TemporaryDirectory() as td:
        one = _pkg(Path(td) / "one", "pkg", {"a.py": b"x = 1\n"})
        two = _pkg(Path(td) / "two", "pkg2", {"b.py": b"y = 2\n"})
        gone = Path(td) / "gone" / "fs_coil"
        assert llmsnitch.build_id([one, gone]) == "unknown"
        assert llmsnitch.build_id([gone]) == "unknown"
        assert re.fullmatch(r"[0-9a-f]{12}", llmsnitch.build_id([one, two]))


def test_version_without_a_build_prints_unknown_and_exits_zero():
    from llmsnitch import cli
    buf = io.StringIO()
    with _unbuildable(), contextlib.redirect_stdout(buf):
        assert cli.main(["--version"]) == 0
    assert buf.getvalue() == "llmsnitch 0.1.0 (build unknown)\n", buf.getvalue()


def test_hook_stop_without_a_build_leaves_builds_as_it_was():
    def body(t):
        with _running("aaaaaaaaaaaa"):
            _stop()
        with _unbuildable():
            _stop()
        m = _meta(t)
        assert m["builds"] == ["aaaaaaaaaaaa"] and m["ended_at"], m
    _with_tmp_store(body)


def test_ingest_without_a_build_stamps_nothing():
    from llmsnitch import ingest
    def body(t, fx):
        with _unbuildable():
            ingest.sweep()
        assert not _meta(t, _CODEX_SID).get("builds")
        assert "build     not recorded\n" in _show(_CODEX_SID)
    _with_codex_fixture(body)


def test_check_without_a_build_keeps_its_exit_code():
    def body(t):
        _seed("s1", _calls(3))
        with _running("aaaaaaaaaaaa"):
            want_rc, _ = _check({"range": "all"})
        with _unbuildable():
            rc, text = _check({"range": "all"})
        assert rc == want_rc == 0
        assert "tool call(s), build unknown\n" in text, text
    _with_tmp_store(body)


def test_rules_without_a_build_keeps_its_exit_code():
    import time
    def body(t):
        _seed("s1", [_pre(-60, "a")], base=time.time())
        with _running("aaaaaaaaaaaa"):
            want_rc, _ = _rules()
        with _unbuildable():
            rc, text = _rules()
        assert rc == want_rc
        assert "tool call(s), build unknown\n" in text, text
    _with_tmp_store(body)


def test_witness_without_a_build_keeps_its_exit_code():
    from tests import test_witness as tw
    def clean(t):
        tw.clean_session(t, tw.T0())
        with _running("aaaaaaaaaaaa"):
            want_rc, _ = tw.cmd([])
        with _unbuildable():
            rc, out = tw.cmd([])
        assert rc == want_rc == 0 and out.splitlines()[0].endswith(", build unknown"), out
    def breach(t):
        tw.nohook_session(t, tw.T0())
        with _running("aaaaaaaaaaaa"):
            want_rc, _ = tw.cmd([])
        with _unbuildable():
            rc, out = tw.cmd([])
        assert rc == want_rc == 1 and out.splitlines()[0].endswith(", build unknown"), out
    tw.w(clean)
    tw.w(breach)


def test_scan_without_a_build_states_unknown_in_text_json_and_report():
    from llmsnitch import scan
    def body(t):
        with _running("aaaaaaaaaaaa"):
            want_rc, _ = _scan(t)
        with _unbuildable():
            rc, text = _scan(t)
            jrc, jtext = _scan(t, "--format", "json")
        assert rc == jrc == want_rc == 0
        assert "build unknown" in text.splitlines()[0], text
        assert json.loads(jtext)["meta"]["build"] == "unknown"
        mp = sorted((t / "scans").glob("*/meta.json"))[-1]
        assert json.loads(mp.read_text())["build"] == "unknown"
        buf = io.StringIO()
        assert scan.cmd_scan(["--report"], buf) == 0
        assert "build unknown" in buf.getvalue(), buf.getvalue()
    _with_tmp_store(body)


def test_depaudit_without_a_build_states_unknown():
    from llmsnitch import depaudit
    def body(t, delivered, errors):
        _write_bulletin(t, [])
        with _unbuildable():
            out = io.StringIO()
            assert depaudit.cmd_depaudit([], out) == 0
            assert "build unknown" in out.getvalue().splitlines()[0], out.getvalue()
            out = io.StringIO()
            assert depaudit.cmd_depaudit(["--format", "json"], out) == 0
        assert json.loads(out.getvalue())["meta"]["build"] == "unknown"
    _with_depaudit_store(body)


def test_patrol_closing_line_without_a_build_keeps_its_exit_code():
    def body(t):
        with _unbuildable(), _passes():
            rc, text = _scan(t, "--patrol")
        assert rc == 0
        assert text.splitlines()[-1] == (
            "patrol: build unknown, scan=0 depaudit=0 witness=0 rules=0 check=0, exit 0"), text
        assert _last_scan_meta(t)[1]["patrol"]["exit"] == 0
    _with_tmp_store(body)


def test_rules_ignores_rows_whose_ts_is_not_a_number():
    import time
    from llmsnitch import store
    def body(t):
        _seed("s1", [_pre(-60, "a")], base=time.time())
        want_rc, _ = _rules()
        for bad in ("x", [1]):
            store.append_event("s1", {"ts": bad, "event": "PreToolUse", "tool": "Bash",
                                      "input": {"command": "ls"}, "tool_use_id": "b"})
        rc, text = _rules()
        assert rc == want_rc and "Traceback" not in text, text
        assert "audited 1 session(s), 1 tool call(s)" in text, text
    _with_tmp_store(body)


def _noon(days_ago):
    """Local noon `days_ago` days back: rows a few minutes apart share a day."""
    import time
    from datetime import datetime, timedelta
    d = datetime.fromtimestamp(time.time()) - timedelta(days=days_ago)
    return d.replace(hour=12, minute=0, second=0, microsecond=0).timestamp()


def _day(ts):
    from datetime import datetime
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


_ALL_KINDS = [_pre(0, "a"),
              ("PostToolUseFailure", 60, {"tool": "Bash", "tool_use_id": "a", "error": True}),
              ("PermissionDenied", 120, {"tool": "Bash", "tool_use_id": "b"})]


def test_rules_young_store_prints_no_capture_start_lines():
    def body(t):
        _seed("s1", _ALL_KINDS, base=_noon(3))      # store is younger than the 7d window
        _rc, text = _rules()
        assert "partial" not in text, text
    _with_tmp_store(body)


def test_rules_kind_first_seen_later_the_same_day_prints_nothing():
    def body(t):
        _seed("s1", [_pre(0, "a")] + _ALL_KINDS[1:], base=_noon(3))
        _seed("s2", [("Stop", -3600, {})], base=_noon(3))   # same day, earlier
        _rc, text = _rules()
        assert "partial" not in text, text
    _with_tmp_store(body)


def test_rules_capture_start_line_needs_a_row_on_an_earlier_day():
    def body(t):
        _seed("s0", [("Stop", 0, {})], base=_noon(4))
        _seed("s1", _ALL_KINDS, base=_noon(3))
        _rc, text = _rules()
        day = _day(_noon(3))
        for label in ("call ids", "failures", "permission denials"):
            assert f"partial — no {label} recorded before {day}\n" in text, text
    _with_tmp_store(body)


def test_rules_window_without_rows_prints_no_never_captured_line():
    import time
    def body(t):
        _seed("s1", [_pre(0, tid=None)], base=time.time() - 3 * _DAY)
        _rc, text = _rules("--since", "1d")
        assert "partial" not in text, text
    _with_tmp_store(body)


def test_check_failure_first_seen_later_the_same_day_prints_nothing():
    def body(t):
        _seed("s1", _calls(2) + [_failure(60)], base=_noon(3))
        _rc, text = _check({"range": "all", "max_tool_fail_rate": 100.0, "health_floor": 0})
        assert "failures" not in text, text
    _with_tmp_store(body)


def test_show_builds_line_is_not_recorded_or_the_string_entries():
    from llmsnitch import store
    def body(t):
        _seed("s1", _calls(1))
        assert "build     not recorded\n" in _show()
        for bad, want in (("abc", "not recorded"), ({"a": 1}, "not recorded"),
                          ([1, None], "not recorded"),
                          (["aaaaaaaaaaaa", 5, "bbbbbbbbbbbb"], "aaaaaaaaaaaa, bbbbbbbbbbbb")):
            meta = store.read_meta("s1")
            meta["builds"] = bad
            store.write_meta("s1", meta)
            assert f"build     {want}\n" in _show(), (bad, _show())
    _with_tmp_store(body)


_OLD_PRE = ("PreToolUse", 0, {"tool": "Bash", "input": {"command": "ls"},
                              "tool_use_id": "o"})   # a row from before plan 021: no bound


def _recap(*argv):
    from llmsnitch import recap
    buf = io.StringIO()
    rc = recap.cmd_recap(list(argv), buf, config_path="/nonexistent")
    return rc, buf.getvalue()


def test_rules_says_strings_before_first_bound_row_may_be_cut():
    def body(t):
        _seed("s0", [_OLD_PRE], base=_noon(4))
        _seed("s1", _ALL_KINDS, base=_noon(3))
        rc, text = _rules()
        assert rc == 0, text
        assert (f"partial — strings recorded before {_day(_noon(3))} may be cut at "
                "2,000 characters without a mark\n") in text, text
    _with_tmp_store(body)


def test_rules_record_without_bound_rows_says_strings_may_be_cut():
    import time
    def body(t):
        _seed("s1", [_OLD_PRE], base=time.time() - 5)
        _rc, text = _rules()
        assert ("partial — recorded strings may be cut at 2,000 characters "
                "without a mark\n") in text, text
    _with_tmp_store(body)


def test_rules_window_of_bound_rows_prints_no_strings_line():
    def body(t):
        _seed("s1", _ALL_KINDS, base=_noon(3))
        _rc, text = _rules()
        assert "may be cut" not in text, text
    _with_tmp_store(body)


def test_rules_says_cut_inputs_were_not_checked_past_the_cut():
    from llmsnitch import hook
    def run(sid, cmd):
        hook.handle("PreToolUse", _payload("PreToolUse", sid=sid, tool_name="Bash",
                                           tool_use_id="f1", tool_input={"command": cmd}))
        hook.handle("PostToolUse", _payload("PostToolUse", sid=sid, tool_name="Bash",
                                            tool_use_id="f1", tool_response={"stdout": ""}))
    def body(t):
        run("late", "echo " + "x" * 3000 + "; git push --force origin main")
        rc, text = _rules()
        assert rc == 0 and "force-push" not in text, text
        assert ("partial — 1 call input(s) cut; "
                "text past the stored part was not checked\n") in text, text
        run("early", "git push --force origin main; echo " + "x" * 3000)
        rc, text = _rules()
        assert rc == 1 and "force-push ran" in text, text
        assert "2 call input(s) cut; " in text, text
    _with_tmp_store(body)


def test_zero_width_padding_cannot_hide_a_cut_command():
    from llmsnitch import hook
    push = "git push --force origin main # "
    def run(sid, cmd):
        hook.handle("PreToolUse", _payload("PreToolUse", sid=sid, tool_name="Bash",
                                           tool_use_id="z1", tool_input={"command": cmd}))
        hook.handle("PostToolUse", _payload("PostToolUse", sid=sid, tool_name="Bash",
                                            tool_use_id="z1", tool_response={"stdout": ""}))
    def body(t):
        from llmsnitch import store
        zw = "​"
        for sid, cmd in (("fake", push + "s" + zw + "k-" + "b" * 20 + zw * 3000),
                         ("ctrl", push + "x" * 3000),
                         ("plain", push + zw * 3000)):
            run(sid, cmd)
            (ev,) = [e for e in store.iter_events(sid) if e["event"] == "PreToolUse"]
            assert ev["input"]["command"].startswith("git push --force origin main"), (sid, ev["input"])
            if sid != "fake":   # padding folded away by a redaction loses no text
                assert ev["cut"] == {"input.command": len(cmd)}, (sid, ev["cut"])
        rc, text = _rules()
        assert rc == 1 and text.count("force-push ran") == 3, text
    _with_tmp_store(body)


def test_budget_padding_cannot_hide_a_command_from_rules():
    from llmsnitch import hook, store
    # built from pieces: a local validator blocks this phrase on a command line
    push = "git " + "push " + "--" + "force" + " origin main # "
    zw = "\u200b"

    def body(t):
        n = 0
        for order in ("pad first", "command first"):
            for tag, cmd in (("plain", push + "x" * 50_000),
                             ("fake", push + "s" + zw + "k-" + "b" * 20 + zw * 3000 + "x" * 50_000)):
                n += 1
                pad = {"description": "d" * 3_000_000}
                pad.update({f"note{i}": "n" * 100_000 for i in range(9)})
                tool_input = ({**pad, "command": cmd} if order == "pad first"
                              else {"command": cmd, **pad})
                sid = f"{order}-{tag}".replace(" ", "-")
                hook.handle("PreToolUse", _payload("PreToolUse", sid=sid, tool_name="Bash",
                                                   tool_use_id=sid, tool_input=tool_input))
                hook.handle("PostToolUse", _payload("PostToolUse", sid=sid, tool_name="Bash",
                                                    tool_use_id=sid,
                                                    tool_response={"stdout": ""}))
                (ev,) = [e for e in store.iter_events(sid) if e["event"] == "PreToolUse"]
                assert ev["input"]["command"].startswith(push[:-2]), (sid, ev["input"]["command"][:60])
                if tag == "plain":   # padding folded away by a redaction loses no text
                    assert ev["cut"].get("input.command") == len(cmd), (sid, ev["cut"])
        rc, text = _rules()
        assert rc == 1 and text.count("force-push ran") == n, text
    _with_tmp_store(body)


def test_rules_cut_line_never_overstates_what_was_checked():
    from llmsnitch import hook, store
    def body(t):
        # the stored command is short, yet a credential value was cut away
        inp = {"command": "echo ok", "password": "p" * 3000}
        hook.handle("PreToolUse", _payload("PreToolUse", tool_name="Bash",
                                           tool_use_id="o1", tool_input=inp))
        (ev,) = list(store.iter_events("s1"))
        assert len(ev["input"]["command"]) < hook._MAX_STR and ev["cut"] == {"input.password": 3000}
        _rc, text = _rules()
        line = next(l for l in text.splitlines() if "call input(s) cut" in l)
        assert "2,000" not in line and "stored part" in line, line
    _with_tmp_store(body)


def test_rules_prints_no_cut_line_when_no_input_was_cut():
    from llmsnitch import hook
    def body(t):
        hook.handle("PreToolUse", _payload("PreToolUse", tool_name="Bash",
                                           tool_input={"command": "ls"}))
        _rc, text = _rules()
        assert "cut at" not in text, text
    _with_tmp_store(body)


def test_recap_says_old_strings_may_be_cut():
    def body(t):
        _seed("s0", [_OLD_PRE], base=_noon(4))
        _seed("s1", _ALL_KINDS, base=_noon(3))
        rc, text = _recap("--since", "7d")
        assert rc == 0, text
        assert (f"partial — strings recorded before {_day(_noon(3))} may be cut at "
                "2,000 characters without a mark\n") in text, text
    _with_tmp_store(body)


def test_recap_prints_no_strings_line_over_bound_rows():
    def body(t):
        _seed("s1", _ALL_KINDS, base=_noon(1))
        rc, text = _recap("--since", "7d")
        assert rc == 0, text
        assert "may be cut" not in text, text
    _with_tmp_store(body)


def test_recap_without_a_bound_row_says_strings_may_be_cut():
    import time
    def body(t):
        _seed("s1", [_OLD_PRE], base=time.time() - 5)
        _rc, text = _recap("--since", "1h")
        assert ("partial — recorded strings may be cut at 2,000 characters "
                "without a mark\n") in text, text
    _with_tmp_store(body)


def test_recap_window_without_rows_prints_no_strings_line():
    def body(t):
        _rc, text = _recap("--since", "1h")
        assert "may be cut" not in text, text
    _with_tmp_store(body)


if __name__ == "__main__":
    sys.exit(run(globals()))
