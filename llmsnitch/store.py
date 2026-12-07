"""Flat-file session store: <base>/sessions/<session-id>/{events.ndjson,meta.json}.

NDJSON, append-only, no database, no daemon. Files 0600 in dirs 0700.
The last line of an in-progress session may be truncated — every reader
tolerates a bad tail (skip, never crash).
"""

import json
import os
import re
import time
from pathlib import Path

from . import UNKNOWN_BUILD


class AmbiguousSession(Exception):
    """Raised by resolve_session when a token prefix matches ≥2 sessions."""
    def __init__(self, candidates):
        self.candidates = candidates
        super().__init__(f"ambiguous prefix matches: {candidates}")


def base_dir():
    return Path(os.environ.get("LLMSNITCH_DIR", "~/.llmsnitch")).expanduser()


def _mkdir_private(d):
    """mkdir -p, then 0700 on d and every ancestor down to base_dir() —
    mkdir(parents=True) creates intermediates at umask default, so a fresh
    machine's first `scan` left ~/.llmsnitch/scans at 0755 (plan 014's bug,
    second instance). Never chmods above base_dir (its parent is $HOME)."""
    d.mkdir(parents=True, exist_ok=True)
    base = base_dir()
    p = d
    while True:
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
        if p == base or base not in p.parents:
            break
        p = p.parent
    return d


def sessions_root():
    return _mkdir_private(base_dir() / "sessions")


# The watched harness is the adversary: a hostile session id must not steer
# our writes (no separators, no traversal). Wider than ingest's 64 — ingest
# store ids ("codex-" + 64-char native id) reach 70 chars.
_SAFE_SID = re.compile(r"[A-Za-z0-9._-]{1,128}")


def _safe_sid(session_id):
    s = str(session_id)
    if _SAFE_SID.fullmatch(s):
        return s
    return re.sub(r"[^A-Za-z0-9._-]", "_", s)[:128] or "unnamed"


def session_dir(session_id):
    return _mkdir_private(sessions_root() / _safe_sid(session_id))


def _chmod_private(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _open_private(path, flags):
    """Create at 0600 — never a first-write window at umask default."""
    return os.open(str(path), flags | os.O_CREAT, 0o600)


def waivers_path():
    return base_dir() / "waivers.json"


def waivers_raw():
    """Every row of the shared waivers file, any surface (D05,
    .wayfinder/quiet-patrol). Writers append to this, never to a filtered
    view, or they silently drop the other surface's waivers."""
    try:
        raw = json.loads(waivers_path().read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return raw if isinstance(raw, list) else []


def append_event(session_id, event):
    p = session_dir(session_id) / "events.ndjson"
    fd = _open_private(p, os.O_WRONLY | os.O_APPEND)
    try:
        os.write(fd, (json.dumps(event, separators=(",", ":")) + "\n").encode())
    finally:
        os.close(fd)
    _chmod_private(p)   # repairs files that predate 0600-at-create


def write_meta(session_id, meta):
    p = session_dir(session_id) / "meta.json"
    with os.fdopen(_open_private(p, os.O_WRONLY | os.O_TRUNC), "w") as f:
        f.write(json.dumps(meta, indent=2))
    _chmod_private(p)


def read_meta(session_id):
    p = sessions_root() / _safe_sid(session_id) / "meta.json"
    try:
        m = json.loads(p.read_text())
        return m if isinstance(m, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def session_builds(meta):
    """The string entries of meta["builds"] if it is a list, else nothing."""
    builds = meta.get("builds")
    return [b for b in builds if isinstance(b, str)] if isinstance(builds, list) else []


def add_build(meta, build):
    """Append `build` to meta["builds"] (first-seen order) unless it is already
    the last entry. A malformed existing field is replaced; an unknown build
    leaves the field as it was."""
    if build == UNKNOWN_BUILD:
        return
    builds = session_builds(meta)
    if not builds or builds[-1] != build:
        builds.append(build)
    meta["builds"] = builds


def iter_events(session_id, needles=()):
    """A session's rows. With `needles`, only lines holding one of those
    substrings are parsed (a cheap pre-filter; the caller still matches)."""
    p = sessions_root() / _safe_sid(session_id) / "events.ndjson"
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return
    for line in lines:
        if needles and not any(n in line for n in needles):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue  # truncated in-progress tail
        if isinstance(ev, dict):
            yield ev


def list_sessions():
    """[(session_id, start_ts)] newest-first by meta started_at,
    else first-event ts, else dir mtime. Cheap: one meta read and
    at most one first-line read per session."""
    root = sessions_root()
    out = []
    for d in root.iterdir():
        if not d.is_dir():
            continue
        sid = d.name
        ts = None
        try:
            m = json.loads((d / "meta.json").read_text())
            if isinstance(m, dict):
                ts = m.get("started_at")
        except (OSError, json.JSONDecodeError):
            pass
        if ts is None:
            try:
                with open(d / "events.ndjson") as f:
                    ev = json.loads(f.readline())
                    if isinstance(ev, dict):
                        ts = ev.get("ts")
            except (OSError, json.JSONDecodeError, ValueError):
                pass
        if ts is None:
            ts = d.stat().st_mtime
        out.append((sid, ts))
    out.sort(key=lambda t: t[1], reverse=True)
    return out


def resolve_session(token):
    """Full sid when token is an exact sid or unique prefix.
    Returns None if nothing matches; raises AmbiguousSession if ≥2 match."""
    sids = [sid for sid, _ in list_sessions()]
    if token in sids:
        return token   # exact match wins over longer ids starting with it
    matches = [s for s in sids if s.startswith(token)]
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    raise AmbiguousSession(matches)


def summarize(session_id):
    """Aggregate counters from events + whatever meta recorded. Cheap enough
    to recompute on read — no counter caching to drift."""
    first_ts = last_ts = None
    tool_calls = errors = denied = interrupted = 0
    tools = {}
    agents = {}
    for ev in iter_events(session_id):
        ts = ev.get("ts") or 0
        first_ts = ts if first_ts is None else min(first_ts, ts)
        last_ts = ts if last_ts is None else max(last_ts, ts)
        evt = ev.get("event")
        if evt in ("PostToolUse", "PostToolUseFailure"):
            tool_calls += 1
            name = ev.get("tool") or "?"
            tools[name] = tools.get(name, 0) + 1
            if ev.get("interrupted"):
                interrupted += 1
            elif ev.get("error"):
                errors += 1
            at = ev.get("agent_type")
            if at:
                agents[at] = agents.get(at, 0) + 1
        elif evt == "PermissionDenied":
            denied += 1
    meta = read_meta(session_id)
    if "error_count" in meta:   # ledger sessions: errors come from meta (C4)
        errors = meta["error_count"]
    return {
        "session_id": session_id,
        "harness": meta.get("harness", "claude-code"),
        "signals_partial": meta.get("signals_partial"),
        "started_at": meta.get("started_at") or first_ts,
        "ended_at": meta.get("ended_at") or last_ts,
        "duration_s": round((last_ts - first_ts), 1) if first_ts and last_ts else 0,
        "tool_calls": tool_calls,
        "errors": errors,
        "tools": tools,
        "total_tokens": meta.get("total_tokens"),
        "cwd": meta.get("cwd", ""),
        "ended": bool(meta.get("ended_at")),
        "denied": denied,
        "interrupted": interrupted,
        "agents": agents,
    }


# Capture kinds a hook-recorded harness can lack: kind -> (label, matcher).
_CAPTURE = {
    "failures": ("failures", lambda ev: ev.get("event") == "PostToolUseFailure"),
    "denials": ("permission denials", lambda ev: ev.get("event") == "PermissionDenied"),
    "call ids": ("call ids", lambda ev: ev.get("event") == "PreToolUse"
                 and bool(ev.get("tool_use_id"))),
    # Rows since plan 021 carry `bound`; before that, input strings were cut
    # at 2,000 characters without a mark.
    "whole strings": ("whole strings", lambda ev: ev.get("event") == "PreToolUse"
                      and "bound" in ev),
}
# A row can match a capture kind only if its text holds one of these.
_CAPTURE_NEEDLES = ("PostToolUseFailure", "PermissionDenied", "tool_use_id", '"bound":')


def capture_starts():
    """{kind: earliest ts} over claude-code sessions, for each capture kind
    that appears in the Record at all. Computed on read, no cache. Sessions
    are read oldest-first and skipped unread once every kind has a start
    earlier than the session's own."""
    starts = {}
    for sid, start in reversed(list_sessions()):
        # ponytail: the skip trusts that a session's rows do not predate its
        # start; a backdated row in a later session would be missed.
        if (len(starts) == len(_CAPTURE) and isinstance(start, (int, float))
                and start >= max(starts.values())):
            continue
        if read_meta(sid).get("harness", "claude-code") != "claude-code":
            continue
        for ev in iter_events(sid, _CAPTURE_NEEDLES):
            ts = ev.get("ts")
            if not isinstance(ts, (int, float)):
                continue
            for kind, (_, match) in _CAPTURE.items():
                if match(ev) and ts < starts.get(kind, ts + 1):
                    starts[kind] = ts
    return starts


def observed_counters():
    """{harness: {"errors": bool, "denied": bool}}: True when that counter is
    non-zero in at least one session of the harness. Computed on read, no
    cache; newest-first, and a harness stops being read once both are seen."""
    observed = {}
    for sid, _ in list_sessions():
        harness = read_meta(sid).get("harness", "claude-code")
        h = observed.setdefault(harness, {"errors": False, "denied": False})
        if all(h.values()):
            continue
        try:
            s = summarize(sid)
        except TypeError:   # a row whose ts is not a number: counters unknown
            continue
        h["errors"] = h["errors"] or bool(s["errors"])
        h["denied"] = h["denied"] or bool(s["denied"])
    return observed


def _local_day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def partial_lines(starts, kinds, first_row):
    """`partial — ...` lines for the capture kinds the window's own hook-recorded
    rows could have lacked. `first_row` is the earliest such row in the window
    (None: the window holds none, so no line). A kind with no start date always
    gets a line; one first recorded later gets a line only when a window row
    lies on an earlier local day than the kind's start day. Kind "whole strings"
    says earlier strings may be cut at the old cap (hook._MAX_STR); the rest say what was
    not recorded."""
    lines = []
    if first_row is None:
        return lines
    for kind in kinds:
        label = _CAPTURE[kind][0]
        first = starts.get(kind)
        if first is None:
            day = ""
        elif _local_day(first_row) < _local_day(first):
            day = _local_day(first)
        else:
            continue
        if kind == "whole strings":
            when = f"strings recorded before {day}" if day else "recorded strings"
            from .hook import _MAX_STR   # hook imports store: import late
            lines.append(f"partial — {when} may be cut at {_MAX_STR:,} characters without a mark")
        else:
            lines.append(f"partial — no {label} recorded" + (f" before {day}" if day else ""))
    return lines


def now():
    return time.time()


def parse_since(val):
    """'12h' / '7d' -> seconds, else None."""
    m = re.fullmatch(r"(\d+)([hd])", val or "")
    return int(m.group(1)) * (3600 if m.group(2) == "h" else 86400) if m else None
