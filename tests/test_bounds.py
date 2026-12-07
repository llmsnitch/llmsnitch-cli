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
from tests.test_llmsnitch import (_CODEX_SID, _payload,  # noqa: E402
                                  _with_codex_fixture, _with_tmp_store)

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
        assert "build     build not recorded\n" in _show()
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


if __name__ == "__main__":
    sys.exit(run(globals()))
