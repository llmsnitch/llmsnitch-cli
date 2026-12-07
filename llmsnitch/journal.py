"""Operator-anchored journal (plan 024, docs/journal.md).

`journal export` appends one entry to <base>/journal.ndjson recording the
byte length and SHA-256 of every hook-recorded session file, chains it to
the previous entry, and prints a Head for the operator to keep OFF this
machine. `journal verify HEAD` recomputes the chain, finds the export the
head names, and checks every file covered up to it still starts with the
recorded bytes. Anything on this machine (chain, journal, salt) is
rewritable by a same-user agent; only the head the operator holds is not.

Read-side plus one appended file: never touches the hook hot path. Verify
never writes. Depends on hook-written events files being append-only
(store.append_event, O_APPEND) — a rewrite of one fails every earlier head.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from datetime import datetime

import llmsnitch

from . import gate, harness, store

USAGE = "usage: llmsnitch journal export | llmsnitch journal verify HEAD\n"
_CHUNK = 1 << 20          # every file is read and hashed in pieces this size
_MAX_LEN = 1 << 32        # ponytail: 4 GiB per covered file (largest seen: 6.2 MB)
_MAX_JOURNAL = 1 << 28    # 256 MiB of journal (an export line is ~20 KB)
_MAX_META = 1 << 20
# A covered path is exactly sessions/<hook session id>/events.ndjson: the ids
# store._safe_sid lets the hook write — no NUL, no surrogate, no separator.
_PATH = re.compile(r"sessions/(%s)/events\.ndjson" % store._SAFE_SID.pattern)
_SHA = re.compile(r"[0-9a-f]{64}")


def _path():
    return store.base_dir() / "journal.ndjson"


def _too_big(p):
    return OSError(errno.EFBIG, "file too large", str(p))


def _read_fd(fd, p, limit):
    """Every byte of the open regular file, read in _CHUNK pieces; OSError
    past `limit` bytes. Nothing in this module reads a file unbounded."""
    parts, n = [], 0
    while True:
        b = os.read(fd, _CHUNK)
        if not b:
            return b"".join(parts)
        n += len(b)
        if n > limit:
            raise _too_big(p)
        parts.append(b)


def _open_regular(p):
    """fd and stat of the regular file at p, fd None when p is something else.
    O_NONBLOCK: a FIFO planted at p must not hang us."""
    fd = os.open(str(p), os.O_RDONLY | os.O_NONBLOCK)
    st = os.fstat(fd)
    if stat.S_ISREG(st.st_mode):
        return fd, st
    os.close(fd)
    return None, st


def _read(p, limit):
    """Bytes of the regular file at p, None when p is something else."""
    fd, _ = _open_regular(p)
    if fd is None:
        return None
    try:
        return _read_fd(fd, p, limit)
    finally:
        os.close(fd)


def _digests(p, lens=None):
    """(size, {n: SHA-256 hex of the first n bytes}) of the regular file at p,
    None when p is something else. Hashes in _CHUNK pieces, never past the
    size at open (a growing live session stops there); claims longer than
    the file get no digest. lens=None: [that size], refused past _MAX_LEN."""
    fd, st = _open_regular(p)
    if fd is None:
        return None
    try:
        size = st.st_size
        if lens is None:
            if size > _MAX_LEN:
                raise _too_big(p)
            lens = [size]
        h, pos, got = hashlib.sha256(), 0, {}
        for n in sorted(set(lens)):
            if n > size:
                break
            while pos < n:
                b = os.read(fd, min(_CHUNK, n - pos))
                if not b:              # cut while we read
                    return pos, got
                h.update(b)
                pos += len(b)
            got[n] = h.hexdigest()
        return size, got
    finally:
        os.close(fd)


def _lines(data):
    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    return lines


def _chain(lines):
    """head_i = SHA-256(head_{i-1} || line_i), head_0 = 32 zero bytes."""
    h, heads = bytes(32), []
    for line in lines:
        h = hashlib.sha256(h + line).digest()
        heads.append(h)
    return heads


def _show_head(b10):
    d = b10.hex() + hashlib.sha256(b10).hexdigest()[:4]
    return "-".join(d[i:i + 4] for i in range(0, 24, 4))


def _parse_head(text):
    """The head's 10 bytes, or None when malformed or the check group fails."""
    d = re.sub(r"[\s-]", "", text).lower()
    if not re.fullmatch(r"[0-9a-f]{24}", d):
        return None
    b10 = bytes.fromhex(d[:20])
    return b10 if hashlib.sha256(b10).hexdigest()[:4] == d[20:] else None


def _ingested(d):
    """Ledger-ingested sessions are rewritten by every sweep: never covered.
    The name test also covers ingest's events-before-meta window."""
    if any(d.name.startswith(n + "-") for n in harness.HARNESSES):
        return True
    try:
        m = json.loads(_read(d / "meta.json", _MAX_META) or b"null")
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(m, dict) and "harness" in m and m["harness"] != "claude-code"


def _session_dirs():
    """Current session directories the hook could have written (named by a safe
    session id); never creates sessions/ (verify must not write). A store
    without sessions/ has none."""
    try:
        return sorted(d for d in (store.base_dir() / "sessions").iterdir()
                      if store._SAFE_SID.fullmatch(d.name) and d.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        return []


def _rel(d):
    return f"sessions/{d.name}/events.ndjson"


def _fmt(ts):
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, ValueError, OSError):
        return "?"


def _covered_files():
    """([{len, path, sha256}] sorted by path, ingested count, eventless count)."""
    files, ingested, eventless = [], 0, 0
    for d in _session_dirs():
        if _ingested(d):
            ingested += 1
            continue
        try:
            r = _digests(d / "events.ndjson")
        except FileNotFoundError:
            r = None
        if r is None:
            eventless += 1
            continue
        size, got = r
        if size not in got:
            raise OSError(f"{d / 'events.ndjson'} shrank while it was sealed")
        files.append({"len": size, "path": _rel(d), "sha256": got[size]})
    files.sort(key=lambda f: f["path"])
    return files, ingested, eventless


def _entry(line):
    """(ts, [(path, len, sha256)]) of one export line, or None unless it has
    exactly the shape export writes. Strict: export refuses to chain after a
    line that fails this, and verify never acts on one."""
    try:
        e = json.loads(line)
        ts, files = e["ts"], e["files"]
        claims = [(f["path"], f["len"], f["sha256"]) for f in files]
    except (ValueError, RecursionError, KeyError, TypeError):
        return None
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    for path, n, sha in claims:
        m = _PATH.fullmatch(path) if isinstance(path, str) else None
        if (not m or m.group(1) in (".", "..") or type(n) is not int
                or not 0 <= n <= _MAX_LEN
                or not isinstance(sha, str) or not _SHA.fullmatch(sha)):
            return None
    return ts, claims


def export(out):
    p = _path()
    try:
        store._mkdir_private(store.base_dir())
        fd = store._open_private(p, os.O_RDWR | os.O_APPEND)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"{p} is not a regular file")
            fcntl.flock(fd, fcntl.LOCK_EX)   # released by close
            data = _read_fd(fd, p, _MAX_JOURNAL)
            bad = next((i for i, x in enumerate(_lines(data), 1) if _entry(x) is None), 0)
            why = ("it ends mid-line" if data and not data.endswith(b"\n") else
                   f"entry {bad} is unreadable" if bad else None)
            if why:
                out.write(f"[ERROR] journal: not appending to {p}: {why}, so no head "
                          "chained after it could verify — inspect it, or start a new "
                          "journal (docs/journal.md)\n")
                return gate.EXIT_OPERATIONAL
            files, ingested, eventless = _covered_files()
            entry = {"build": llmsnitch.build_id(), "files": files,
                     "salt": os.urandom(16).hex(), "ts": time.time(), "v": 1}
            line = json.dumps(entry, separators=(",", ":"), sort_keys=True).encode()
            lines = _lines(data) + [line]
            head = _show_head(_chain(lines)[-1][:10])
            if os.write(fd, line + b"\n") != len(line) + 1:
                raise OSError("short write")
        finally:
            os.close(fd)
        store._chmod_private(p)
    except OSError as e:
        out.write(f"[ERROR] journal: {e}\n")
        return gate.EXIT_OPERATIONAL
    total = sum(f["len"] for f in files)
    out.write(f"journal: export {len(lines)} written to {p}, build {entry['build']}\n"
              f"covered: {len(files)} hook-recorded session file(s), {total:,} bytes, "
              f"as of {_fmt(entry['ts'])}\n"
              f"not covered: {ingested} ingested session(s), {eventless} session(s) "
              "without events, every meta.json and every other store file\n"
              f"head: {head}\n"
              "Copy the head off this machine now (phone or paper). A copy kept on "
              "this machine proves nothing: whatever can edit the Record can edit it too.\n"
              f"Later: llmsnitch journal verify {head}\n")
    return gate.EXIT_PASS


def _not_covered(out, grown=None, uncovered=None, ingested=None, later=0, first=None):
    """What the head does not cover, printed on every run. Counts and the
    first export's time are known only once an export matched (session counts
    only when sessions/ could be listed)."""
    grown = "" if grown is None else f" ({grown} covered file(s) have grown since)"
    uncovered = "" if uncovered is None else f"{uncovered} "
    ingested = "" if ingested is None else f"{ingested} "
    first = "the first export" if first is None else f"export 1 ({_fmt(first)})"
    out.write("not covered by this head:\n"
              f"  - rows appended after the export{grown}\n"
              f"  - {uncovered}session(s) with no covered file: created after the "
              "export, or without events\n"
              f"  - {ingested}ingested session(s): rewritten by every ingest sweep, "
              "never covered\n"
              "  - meta.json files and every other file in the store\n")
    if later:
        out.write(f"  - {later} later export(s) in the journal\n")
    out.write(f"  - anything changed before {first}: an export proves "
              "\"unchanged since\", nothing earlier\n"
              "  - rows written while an agent controlled capture, and anything "
              "done as root or by you\n")


def _stop(out, line, code):
    """A verdict reached before any export matched."""
    out.write(line + "\n")
    _not_covered(out)
    return code


def verify(text, out):
    """Never writes, never creates a directory."""
    out.write(f"journal verify: build {llmsnitch.build_id()}\n")
    b10 = _parse_head(text)
    if b10 is None:
        return _stop(out, f"[ERROR] {text!r} is not a journal head (6 groups of 4 hex "
                     "digits, last group a check) — recheck your copy",
                     gate.EXIT_OPERATIONAL)
    head, p = _show_head(b10), _path()
    try:
        data = _read(p, _MAX_JOURNAL)
    except (FileNotFoundError, NotADirectoryError):
        data = None
    except OSError as e:
        return _stop(out, f"[ERROR] journal: {e}", gate.EXIT_OPERATIONAL)
    if data is None:
        return _stop(out, f"[ALTERED] no journal at {p}: the journal that produced this "
                     "head is gone — the store was replaced or the journal deleted since "
                     "the export.", gate.EXIT_BREACH)
    lines = _lines(data)
    heads = [h[:10] for h in _chain(lines)]
    if b10 not in heads:
        return _stop(out, f"[ALTERED] no export in {p} has head {head}: the journal was "
                     "edited or replaced, or this head belongs to another store",
                     gate.EXIT_BREACH)
    k = heads.index(b10) + 1
    claims, stamps = {}, []
    for i, line in enumerate(lines[:k], 1):
        e = _entry(line)
        if e is None:
            return _stop(out, f"[ERROR] journal entry {i} unreadable",
                         gate.EXIT_OPERATIONAL)
        stamps.append(e[0])
        for path, n, sha in e[1]:
            claims.setdefault(path, []).append((n, sha, i))
    altered = errors = grown = 0
    for path in sorted(claims):
        want = claims[path]
        try:
            r = _digests(store.base_dir() / path, [n for n, _, _ in want])
        except (FileNotFoundError, NotADirectoryError):
            r = None
        except (OSError, ValueError, MemoryError) as e:   # never a traceback
            errors += 1
            out.write(f"[ERROR] cannot read {path} "
                      f"({getattr(e, 'strerror', None) or e}): not verified\n")
            continue
        if r is None:
            altered += 1
            n, _, i = want[0]
            out.write(f"[ALTERED] {path}: missing (covered by export {i}, "
                      f"{_fmt(stamps[i - 1])})\n")
            continue
        size, got = r
        for n, sha, i in want:
            if n not in got:          # longer than the file: never read past it
                msg = f"shorter than at export {i} ({size:,} of {n:,} bytes)"
            elif got[n] != sha:
                msg = f"first {n:,} bytes differ from export {i}"
            else:
                continue
            altered += 1
            out.write(f"[ALTERED] {path}: {msg}\n")
            break
        else:
            grown += size > max(got)
    when = _fmt(stamps[-1])
    if altered:
        out.write(f"[ALTERED] {altered} of {len(claims)} covered file(s) no longer match "
                  f"head {head} (export {k}, {when})\n")
    elif not errors:
        out.write(f"[OK] head {head} is export {k} of {len(lines)} ({when}): "
                  f"{len(claims)} covered file(s) in {k} export(s) still start with the "
                  "recorded bytes\n")
    try:
        dirs = [d for d in _session_dirs() if _rel(d) not in claims]
        ingested = sum(1 for d in dirs if _ingested(d))
        uncovered = len(dirs) - ingested
    except OSError:
        ingested = uncovered = None
    _not_covered(out, grown, uncovered, ingested, len(lines) - k, stamps[0])
    if altered:
        return gate.EXIT_BREACH
    return gate.EXIT_OPERATIONAL if errors else gate.EXIT_PASS


def cmd_journal(argv, out):
    if argv == ["export"]:
        return export(out)
    if len(argv) >= 2 and argv[0] == "verify":
        return verify(" ".join(argv[1:]), out)
    out.write(USAGE)
    return gate.EXIT_OPERATIONAL
