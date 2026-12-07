#!/usr/bin/env python3
"""Plan 024: operator-anchored journal — export a head, verify the Record
against it. Stdlib only, no network; every test runs on a temp store.

Run: python3 tests/test_journal.py
"""

import contextlib
import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import cli, hook, journal  # noqa: E402
from tests._seams import run  # noqa: E402
from tests.test_llmsnitch import _payload, _with_tmp_store  # noqa: E402

_HEAD = re.compile(r"^head: ([0-9a-f]{4}(?:-[0-9a-f]{4}){5})$", re.M)


def _rows(sid, n, tag="r"):
    for i in range(n):
        hook.handle("PreToolUse", _payload(
            "PreToolUse", sid=sid, tool_name="Bash",
            tool_input={"command": f"echo {tag} {sid} {i}"}))


def _seed(t, ingested=False, eventless=False):
    """Two hook sessions (s1, s2) through the real handler; optionally one
    ingested codex session and one session directory holding only meta.json."""
    _rows("s1", 4)
    _rows("s2", 3)
    if ingested:
        d = t / "sessions" / "codex-abc123"
        d.mkdir(parents=True)
        (d / "events.ndjson").write_text('{"event":"session_start","harness":"codex"}\n')
        (d / "meta.json").write_text(json.dumps({"session_id": "codex-abc123",
                                                 "harness": "codex"}))
    if eventless:
        d = t / "sessions" / "s3"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps({"session_id": "s3"}))


def _run(*argv):
    out = io.StringIO()
    rc = journal.cmd_journal(list(argv), out)
    return rc, out.getvalue()


def _export():
    rc, text = _run("export")
    assert rc == 0, text
    m = _HEAD.search(text)
    assert m, text
    return m.group(1), text


def _verify(head):
    return _run("verify", head)


def _ok(head):
    rc, text = _verify(head)
    assert rc == 0, text
    assert "[OK]" in text, text
    return text


def _events(t, sid):
    return t / "sessions" / sid / "events.ndjson"


def _journal(t):
    return t / "journal.ndjson"


# --- export ---------------------------------------------------------------

def test_export_prints_head_and_appends_one_entry():
    def body(t):
        _seed(t)
        head, text = _export()
        assert "Copy the head off this machine now (phone or paper)." in text, text
        assert f"Later: llmsnitch journal verify {head}\n" in text, text
        assert "covered: 2 hook-recorded session file(s)," in text, text
        assert re.search(r"^journal: export 1 written to .*journal\.ndjson, build "
                         r"([0-9a-f]{12}|unknown)$", text, re.M), text
        lines = _journal(t).read_bytes().splitlines()
        assert len(lines) == 1, lines
        entry = json.loads(lines[0])
        paths = [f["path"] for f in entry["files"]]
        assert paths == ["sessions/s1/events.ndjson", "sessions/s2/events.ndjson"], paths
        f1 = entry["files"][0]
        assert f1["len"] == len(_events(t, "s1").read_bytes()), f1
        assert re.fullmatch(r"[0-9a-f]{64}", f1["sha256"]), f1
        assert re.fullmatch(r"[0-9a-f]{32}", entry["salt"]), entry
        assert entry["v"] == 1, entry
    _with_tmp_store(body)


def test_journal_file_0600_and_dir_0700():
    def body(t):
        _seed(t)
        os.chmod(t, 0o755)
        old = os.umask(0o022)
        try:
            _export()
        finally:
            os.umask(old)
        assert _journal(t).stat().st_mode & 0o777 == 0o600, oct(_journal(t).stat().st_mode)
        assert t.stat().st_mode & 0o777 == 0o700, oct(t.stat().st_mode)
    _with_tmp_store(body)


def test_export_refuses_journal_ending_mid_line():
    def body(t):
        _seed(t)
        _export()
        with open(_journal(t), "ab") as f:
            f.write(b'{"build":"cut')
        before = _journal(t).read_bytes()
        rc, text = _run("export")
        assert rc == 2, text
        assert "[ERROR]" in text, text
        assert "head:" not in text, text
        assert _journal(t).read_bytes() == before
    _with_tmp_store(body)


# --- verify ---------------------------------------------------------------

def _altered(head, path):
    rc, text = _verify(head)
    assert rc == 1, text
    assert re.search(rf"^\[ALTERED\] {re.escape(path)}: ", text, re.M), text
    assert "no longer match head" in text and "[OK]" not in text, text
    return text


def test_verify_passes_on_untouched_store():
    def body(t):
        _seed(t)
        head, _ = _export()
        text = _ok(head)
        assert re.search(r"^journal verify: build ([0-9a-f]{12}|unknown)$", text, re.M), text
        assert re.search(rf"^\[OK\] head {head} is export 1 of 1 \(.+\): 2 covered "
                         r"file\(s\) in 1 export\(s\) still start with the recorded bytes$",
                         text, re.M), text
    _with_tmp_store(body)


def test_verify_passes_after_live_session_grows():
    def body(t):
        _seed(t)
        head, _ = _export()
        _rows("s1", 2, tag="later")
        _rows("s9", 2)
        text = _ok(head)
        assert "rows appended after the export (1 covered file(s) have grown since)" in text, text
        assert "1 session(s) with no covered file" in text, text
    _with_tmp_store(body)


def test_verify_detects_edited_line():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        p = _events(t, "s1")
        data = p.read_bytes()
        i = data.index(b"echo r s1 1") + len(b"echo r s1 ")
        p.write_bytes(data[:i] + b"7" + data[i + 1:])
        assert len(p.read_bytes()) == len(data)
        text = _altered(head, "sessions/s1/events.ndjson")
        assert "differ from export 1" in text, text
    _with_tmp_store(body)


def test_verify_detects_deleted_lines():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        p = _events(t, "s1")
        lines = p.read_bytes().splitlines(keepends=True)
        p.write_bytes(b"".join(lines[:1] + lines[2:]))
        _altered(head, "sessions/s1/events.ndjson")
    _with_tmp_store(body)


def test_verify_detects_reordered_lines():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        p = _events(t, "s2")
        before = p.read_bytes()
        lines = before.splitlines(keepends=True)
        lines[0], lines[1] = lines[1], lines[0]
        p.write_bytes(b"".join(lines))
        assert len(p.read_bytes()) == len(before) and p.read_bytes() != before
        text = _altered(head, "sessions/s2/events.ndjson")
        assert "differ" in text, text
    _with_tmp_store(body)


def test_verify_detects_truncated_tail():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        p = _events(t, "s1")
        lines = p.read_bytes().splitlines(keepends=True)
        p.write_bytes(b"".join(lines[:-1]))
        text = _altered(head, "sessions/s1/events.ndjson")
        assert "shorter than at export 1" in text, text
    _with_tmp_store(body)


def test_verify_detects_replaced_file():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        p = _events(t, "s2")
        forged = t / "forged.ndjson"
        forged.write_bytes(b'{"event":"PreToolUse","tool":"Read"}\n' * 40)
        assert len(forged.read_bytes()) > len(p.read_bytes())
        os.replace(forged, p)
        _altered(head, "sessions/s2/events.ndjson")
    _with_tmp_store(body)


def test_verify_detects_deleted_session():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        os.rename(t / "sessions" / "s1", t / "s1-moved")
        text = _altered(head, "sessions/s1/events.ndjson")
        assert "missing (covered by export 1" in text, text
    _with_tmp_store(body)


def test_verify_detects_replaced_store():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        os.rename(t, t.parent / "store-original")
        t.mkdir()
        _rows("s1", 2, tag="forged")
        _rows("s5", 3, tag="forged")
        forged_head, _ = _export()
        rc, text = _verify(head)
        assert rc == 1, text
        assert "[ALTERED] no export in" in text and "[OK]" not in text, text
        _ok(forged_head)
    _with_tmp_store(body)


def test_verify_detects_rewritten_journal_entry():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        p = _events(t, "s1")
        data = p.read_bytes().replace(b"echo r s1 0", b"echo r s1 X")
        p.write_bytes(data)
        entry = json.loads(_journal(t).read_bytes())
        for f in entry["files"]:
            if f["path"] == "sessions/s1/events.ndjson":
                f["len"], f["sha256"] = len(data), hashlib.sha256(data).hexdigest()
        _journal(t).write_bytes(json.dumps(entry, separators=(",", ":"),
                                           sort_keys=True).encode() + b"\n")
        rc, text = _verify(head)
        assert rc == 1, text
        assert "[ALTERED] no export in" in text, text
    _with_tmp_store(body)


def test_verify_detects_alteration_before_latest_export():
    def body(t):
        _seed(t)
        head1, _ = _export()
        _ok(head1)
        p = _events(t, "s2")
        p.write_bytes(b"".join(p.read_bytes().splitlines(keepends=True)[:-1]))
        head2, _ = _export()
        text = _altered(head2, "sessions/s2/events.ndjson")
        assert "shorter than at export 1" in text, text
        assert "(export 2, " in text, text
    _with_tmp_store(body)


_NOT_COVERED = ("not covered by this head:", "rows appended after the export",
                "with no covered file", "meta.json", "nothing earlier",
                "as root or by you")


def test_verify_names_what_it_does_not_cover():
    def body(t):
        _seed(t, ingested=True, eventless=True)
        head, _ = _export()
        text = _ok(head)
        for s in _NOT_COVERED + ("1 ingested session(s)",):
            assert s in text, (s, text)
        p = _events(t, "s1")
        p.write_bytes(p.read_bytes().replace(b"echo r s1 2", b"echo r s1 Z"))
        rc, text = _verify(head)
        assert rc == 1 and "[ALTERED]" in text, text
        rc, text2 = _verify("0000-0000-0000")
        assert rc == 2 and "[ERROR]" in text2, text2
        for out in (text, text2):
            for s in _NOT_COVERED:
                assert s in out, (s, out)
    _with_tmp_store(body)


def test_ingested_and_eventless_sessions_not_covered():
    def body(t):
        _seed(t, ingested=True, eventless=True)
        head, text = _export()
        assert "not covered: 1 ingested session(s), 1 session(s) without events" in text, text
        entry = json.loads(_journal(t).read_bytes())
        paths = [f["path"] for f in entry["files"]]
        assert paths == ["sessions/s1/events.ndjson", "sessions/s2/events.ndjson"], paths
        _ok(head)
        (t / "sessions" / "codex-abc123" / "events.ndjson").write_text('{"rewritten":1}\n')
        (t / "sessions" / "s1" / "meta.json").write_text('{"session_id":"s1","forged":1}')
        _ok(head)
    _with_tmp_store(body)


def test_verify_malformed_head_is_operational():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        digits = head.replace("-", "")
        flip = "0" if digits[-1] != "0" else "1"
        for bad in (head[:-5], head[:-1] + "g", digits[:-1] + flip):
            rc, text = _verify(bad)
            assert rc == 2, (bad, text)
            assert "recheck your copy" in text, (bad, text)
            assert "[ALTERED]" not in text, (bad, text)
    _with_tmp_store(body)


def test_verify_without_journal_is_altered():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        os.unlink(_journal(t))
        rc, text = _verify(head)
        assert rc == 1, text
        assert "[ALTERED] no journal at" in text, text
        assert "the journal that produced this head is gone" in text, text
        assert "not covered by this head:" in text, text
    _with_tmp_store(body)


def test_verify_accepts_head_in_any_case_and_spacing():
    def body(t):
        _seed(t)
        head, _ = _export()
        for form in (head.upper(), head.replace("-", " "), head.replace("-", "")):
            _ok(form)
        rc, text = _run("verify", *head.split("-"))
        assert rc == 0, text
    _with_tmp_store(body)


def test_each_export_head_verifies():
    def body(t):
        _seed(t)
        heads = []
        for i in range(3):
            heads.append(_export()[0])
            _rows("s1", 1, tag=f"between{i}")
        assert len(set(heads)) == 3, heads
        for k, h in enumerate(heads, 1):
            text = _ok(h)
            assert f"is export {k} of 3" in text, text
        assert "2 later export(s)" in _ok(heads[0])
        assert "later export(s)" not in _ok(heads[2])
    _with_tmp_store(body)


def test_export_with_no_sessions_covers_nothing():
    def body(t):
        head, text = _export()
        assert "covered: 0 hook-recorded session file(s), 0 bytes" in text, text
        assert not (t / "sessions").exists()
        _ok(head)
    _with_tmp_store(body)


def _snapshot(root):
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for n in dirnames + filenames:
            st = os.lstat(os.path.join(dirpath, n))
            snap[os.path.join(dirpath, n)] = (st.st_size, st.st_mtime_ns)
    return snap


def test_verify_writes_nothing():
    def body(t):
        _seed(t)
        head, _ = _export()
        for arg in (head, "not-a-head"):
            before = _snapshot(t)
            _verify(arg)
            assert _snapshot(t) == before, arg
        bare = t.parent / "bare"
        bare.mkdir()
        os.environ["LLMSNITCH_DIR"] = str(bare)
        try:
            before = _snapshot(bare)
            rc, text = _verify(head)
            assert rc == 1, text
            assert _snapshot(bare) == before == {}, _snapshot(bare)
            assert not (bare / "journal.ndjson").exists()
            assert not (bare / "sessions").exists()
        finally:
            os.environ["LLMSNITCH_DIR"] = str(t)
    _with_tmp_store(body)


def test_unreadable_covered_file_is_operational():
    if os.geteuid() == 0:
        return
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        p = _events(t, "s2")
        os.chmod(p, 0)
        try:
            rc, text = _verify(head)
        finally:
            os.chmod(p, 0o600)
        assert rc == 2, text
        assert "cannot read sessions/s2/events.ndjson" in text, text
        assert "[ALTERED]" not in text and "[OK]" not in text, text
    _with_tmp_store(body)


def _head_of(journal_bytes):
    """The head of the last line, computed from the spec (plan 024 "Chain and
    head"), for entries chained by hand."""
    h = bytes(32)
    for line in journal_bytes.splitlines():
        h = hashlib.sha256(h + line).digest()
    d = h[:10].hex() + hashlib.sha256(h[:10]).hexdigest()[:4]
    return "-".join(d[i:i + 4] for i in range(0, 24, 4))


_HOSTILE = ({"len": 10 ** 17, "path": "sessions/s1/events.ndjson"},
            {"len": 1, "path": "sessions/s\u0000x/events.ndjson"},
            {"len": 1, "path": "sessions/\ud800/events.ndjson"},
            {"len": 1, "path": "../../outside/events.ndjson"},
            {"len": 1, "path": "sessions/s1/meta.json"})


def test_hostile_entries_never_crash_export_or_verify():
    def body(t):
        _seed(t)
        head, _ = _export()
        _ok(head)
        clean = _journal(t).read_bytes()
        legit = clean.splitlines()[-1]
        for f in _HOSTILE:
            f = dict(f, sha256="0" * 64)
            line = json.dumps({"build": "x", "files": [f], "salt": "0" * 32,
                               "ts": 1.0, "v": 1}, separators=(",", ":"),
                              sort_keys=True).encode()
            _journal(t).write_bytes(clean + line + b"\n")
            rc, text = _run("export")
            assert rc == 2 and "[ERROR]" in text and "head:" not in text, (f, text)
            assert _journal(t).read_bytes() == clean + line + b"\n", f
            forged = clean + line + b"\n" + legit + b"\n"
            _journal(t).write_bytes(forged)
            rc, text = _verify(_head_of(forged))
            assert rc in (1, 2), (f, text)
            assert "[ALTERED]" in text or "[ERROR]" in text, (f, text)
            assert "[OK]" not in text and "not covered by this head:" in text, (f, text)
        _journal(t).write_bytes(clean)
        _ok(head)
    _with_tmp_store(body)


def test_large_file_is_hashed_in_chunks():
    def body(t):
        _seed(t)
        p = _events(t, "s1")
        with open(p, "ab") as fh:
            fh.write(b'{"pad":"' + b"x" * 20000 + b'"}\n')
        sizes, real_read = [], os.read

        def spy(fd, n):
            sizes.append(n)
            return real_read(fd, n)
        old_chunk, journal._CHUNK = journal._CHUNK, 4096
        os.read = spy
        try:
            head, _ = _export()
            _ok(head)
            assert sizes and max(sizes) <= 4096, max(sizes)
            data = p.read_bytes()
            i = data.rindex(b"x")
            p.write_bytes(data[:i] + b"y" + data[i + 1:])
            rc, text = _verify(head)
            assert rc == 1 and "[ALTERED] sessions/s1/events.ndjson: first" in text, text
            assert max(sizes) <= 4096, max(sizes)
        finally:
            os.read = real_read
            journal._CHUNK = old_chunk
        old_max, journal._MAX_LEN = journal._MAX_LEN, 10000
        try:
            before = _journal(t).read_bytes()
            rc, text = _run("export")
            assert rc == 2 and "[ERROR]" in text and "head:" not in text, text
            assert _journal(t).read_bytes() == before
        finally:
            journal._MAX_LEN = old_max
    _with_tmp_store(body)


def test_cli_dispatches_journal_and_help_lists_it():
    def main(*argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(list(argv))
        return rc, buf.getvalue()

    def body(t):
        _seed(t)
        rc, text = main("--help")
        assert rc == 0, text
        assert "llmsnitch journal export" in text and "llmsnitch journal verify" in text, text
        rc, text = main("journal", "export")
        assert rc == 0 and _HEAD.search(text), text
        assert main("journal", "verify", _HEAD.search(text).group(1))[0] == 0
        for argv in (["journal"], ["journal", "verify"], ["journal", "frob"]):
            rc, text = main(*argv)
            assert rc == 2, (argv, text)
            assert text.startswith("usage: llmsnitch journal"), (argv, text)
    _with_tmp_store(body)


if __name__ == "__main__":
    sys.exit(run(globals()))
