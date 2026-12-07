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


def _path():
    return store.base_dir() / "journal.ndjson"


def _read(p, limit=-1):
    """Bytes of the regular file at p (at most `limit`), None when p is
    something else. O_NONBLOCK: a FIFO planted at p must not hang us."""
    fd = os.open(str(p), os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(limit)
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
        m = json.loads(_read(d / "meta.json") or b"null")   # never blocks on a FIFO
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(m, dict) and "harness" in m and m["harness"] != "claude-code"


def _session_dirs():
    """Current session directories; never creates sessions/ (verify must not
    write). A store without sessions/ has none."""
    try:
        return sorted(d for d in (store.base_dir() / "sessions").iterdir() if d.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        return []


def _rel(d):
    return f"sessions/{d.name}/events.ndjson"


def _fmt(ts):
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, ValueError, OSError, TypeError):
        return "?"


def _covered_files():
    """([{len, path, sha256}] sorted by path, ingested count, eventless count)."""
    files, ingested, eventless = [], 0, 0
    for d in _session_dirs():
        if _ingested(d):
            ingested += 1
            continue
        try:
            data = _read(d / "events.ndjson")
        except FileNotFoundError:
            data = None
        if data is None:
            eventless += 1
            continue
        files.append({"len": len(data), "path": _rel(d),
                      "sha256": hashlib.sha256(data).hexdigest()})
    files.sort(key=lambda f: f["path"])
    return files, ingested, eventless


_SHA = re.compile(r"[0-9a-f]{64}")


def _entry(line):
    """(ts, [(path, len, sha256)]) of one export line, or None if its shape
    is wrong. Paths must stay one directory below sessions/."""
    try:
        e = json.loads(line)
        ts, files = e["ts"], e["files"]
        claims = [(f["path"], f["len"], f["sha256"]) for f in files]
    except (ValueError, RecursionError, KeyError, TypeError):
        return None
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    for path, n, sha in claims:
        parts = path.split("/") if isinstance(path, str) else []
        if (len(parts) != 3 or parts[0] != "sessions" or parts[2] != "events.ndjson"
                or parts[1] in ("", ".", "..") or isinstance(n, bool)
                or not isinstance(n, int) or n < 0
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
            with os.fdopen(fd, "rb", closefd=False) as f:
                data = f.read()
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


def _shown(path):
    """A path fit for the terminal: session dir names are not ours to trust
    (a crafted name must not print a fake verdict line)."""
    return path if path.isprintable() else ascii(path)


def _not_covered(out, m):
    """What the head does not cover — printed on every run. m is None when no
    export matched, else dict(grown, uncovered, ingested, later, first_ts);
    uncovered/ingested are None when sessions/ could not be listed."""
    m = m or {}
    n = lambda k, s: f"{m[k]} {s}" if m.get(k) is not None else s  # noqa: E731
    grown = f" ({m['grown']} covered file(s) have grown since)" if m else ""
    first = f"export 1 ({_fmt(m['first_ts'])})" if m else "the first export"
    out.write("not covered by this head:\n"
              f"  - rows appended after the export{grown}\n"
              f"  - {n('uncovered', 'session(s)')} with no covered file: created after "
              "the export, or without events\n"
              f"  - {n('ingested', 'ingested session(s)')}: rewritten by every ingest "
              "sweep, never covered\n"
              "  - meta.json files and every other file in the store\n")
    if m.get("later"):
        out.write(f"  - {m['later']} later export(s) in the journal\n")
    out.write(f"  - anything changed before {first}: an export proves "
              "\"unchanged since\", nothing earlier\n"
              "  - rows written while an agent controlled capture, and anything "
              "done as root or by you\n")


def verify(text, out):
    """Never writes, never creates a directory."""
    out.write(f"journal verify: build {llmsnitch.build_id()}\n")
    b10 = _parse_head(text)
    if b10 is None:
        out.write(f"[ERROR] {text!r} is not a journal head (6 groups of 4 hex digits, "
                  "last group a check) — recheck your copy\n")
        _not_covered(out, None)
        return gate.EXIT_OPERATIONAL
    head = _show_head(b10)
    base, p = store.base_dir(), _path()
    try:
        data = _read(p)
    except (FileNotFoundError, NotADirectoryError):
        data = None
    except OSError as e:
        out.write(f"[ERROR] journal: {e}\n")
        _not_covered(out, None)
        return gate.EXIT_OPERATIONAL
    if data is None:
        out.write(f"[ALTERED] no journal at {p}: the journal that produced this head "
                  "is gone — the store was replaced or the journal deleted since the "
                  "export.\n")
        _not_covered(out, None)
        return gate.EXIT_BREACH
    lines = _lines(data)
    heads = [h[:10] for h in _chain(lines)]
    if b10 not in heads:
        out.write(f"[ALTERED] no export in {p} has head {head}: the journal was edited "
                  "or replaced, or this head belongs to another store\n")
        _not_covered(out, None)
        return gate.EXIT_BREACH
    k = heads.index(b10) + 1
    claims, stamps = {}, []
    for i, line in enumerate(lines[:k], 1):
        e = _entry(line)
        if e is None:
            out.write(f"[ERROR] journal entry {i} unreadable\n")
            _not_covered(out, None)
            return gate.EXIT_OPERATIONAL
        stamps.append(e[0])
        for path, n, sha in e[1]:
            claims.setdefault(path, []).append((n, sha, i))
    altered = errors = grown = 0
    for path in sorted(claims):
        want = claims[path]
        top = max(n for n, _, _ in want)
        try:
            have = _read(base / path, top + 1)
        except (FileNotFoundError, NotADirectoryError):
            have = None
        except OSError as e:
            errors += 1
            out.write(f"[ERROR] cannot read {_shown(path)} ({e.strerror or e}): "
                      "not verified\n")
            continue
        if have is None:
            altered += 1
            n, _, i = want[0]
            out.write(f"[ALTERED] {_shown(path)}: missing (covered by export {i}, "
                      f"{_fmt(stamps[i - 1])})\n")
            continue
        for n, sha, i in want:
            if len(have) < n:
                msg = f"shorter than at export {i} ({len(have):,} of {n:,} bytes)"
            elif hashlib.sha256(have[:n]).hexdigest() != sha:
                msg = f"first {n:,} bytes differ from export {i}"
            else:
                continue
            altered += 1
            out.write(f"[ALTERED] {_shown(path)}: {msg}\n")
            break
        else:
            grown += len(have) > top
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
    _not_covered(out, {"grown": grown, "uncovered": uncovered, "ingested": ingested,
                       "later": len(lines) - k, "first_ts": stamps[0]})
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
