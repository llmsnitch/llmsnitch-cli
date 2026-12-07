"""Unwitnessed work: Claude Code's own Ledger vs the llmsnitch hook record.

The Ledger (`$CLAUDE_CONFIG_DIR/projects/*/<sid>.jsonl`, else
`~/.claude/projects`) is a second witness. Two tests compare it with the
store:

- turn test: every turn-end (`system`/`stop_hook_summary` line) names the
  hook command `llmsnitch hook ` among its `hookInfos`;
- call test: every finished, non-rejected `tool_use` in a witnessed turn has
  a store row carrying its `tool_use_id`.

Metadata only: of each Ledger line we read `type`, `subtype`, `timestamp`,
`cwd`, `permissionMode`, `hookInfos[].command`, `hookErrors` (substring test
only) and the `type`/`id`/`name` and `tool_use_id`/`is_error` of message
content blocks. Message text, tool inputs, tool results, thinking and cost
fields are never read into a value, rendered, routed or persisted.

`collect`, `patrol`, `session_line`, `recap_line` and `route` never raise.
"""

import bisect
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import llmsnitch

from . import store

HOOK_MARK = "llmsnitch hook "
DEFAULT_WINDOW = 7 * 86400
STATE_FILE = "witness-state.json"
ID_CAP = 100                     # tool_use_id length in keys and state
STRETCH_KINDS = ("no_hooks", "hook_erroring")
_NAME_OK = re.compile(r"[^A-Za-z0-9_.:\-]")
_SID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")   # never ".", "..", "-x"
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_FRAC = re.compile(r"^(.*T\d\d:\d\d:\d\d)\.(\d+)(.*)$")

LABELS = {"record_stopped": "record stopped partway", "missed_call": "missed call"}
ACTIONS = {
    "no_hooks": "re-wire: llmsnitch setup --write (from a plain terminal)",
    "hook_erroring": "fix the install (pipx install --force …)",
    "missed_call": "investigate that call: llmsnitch show {pfx}",
    "record_stopped": "investigate who changed the hook wiring and what ran after {hm}",
}


# --- small formatters (local; recap/cli are not imported: no cycles) ---------

def _local(ts, fmt):
    try:
        return datetime.fromtimestamp(ts).strftime(fmt)
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _ymdhm(ts):
    return _local(ts, "%Y-%m-%d %H:%M")


def _hm(ts):
    return _local(ts, "%H:%M")


def _hms(ts):
    return _local(ts, "%H:%M:%S")


def _tilde(path):
    home = os.path.expanduser("~")
    if home and home != "/" and (path == home or path.startswith(home + "/")):
        return "~" + path[len(home):]
    return path


def _clean(v, cap=300):
    """Ledger metadata shown on a terminal or in a banner: no control
    characters (escape sequences), bounded length."""
    return _CTRL.sub("?", v)[:cap] if isinstance(v, str) else ""


def _iso(v):
    """Ledger ISO-8601 timestamp (`Z` suffix) -> epoch float, else None."""
    if not isinstance(v, str) or not v or len(v) > 64:
        return None
    s = v[:-1] + "+00:00" if v.endswith("Z") else v
    m = _FRAC.match(s)
    if m:   # 3.9's fromisoformat takes exactly 3 or 6 fraction digits
        s = m.group(1) + "." + (m.group(2) + "000000")[:6] + m.group(3)
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    try:
        return d.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _tool_name(v):
    """A tool name is metadata, but the watched harness is the adversary:
    keep it short and in a plain alphabet."""
    return _NAME_OK.sub("_", v)[:64] if isinstance(v, str) and v else "?"


# --- Ledger discovery ---------------------------------------------------------

def ledger_root():
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg:
        return Path(cfg).expanduser() / "projects"
    return Path("~/.claude/projects").expanduser()


def _probe_root(root):
    """None when the Ledger root is listable, else an operational error.
    Explicit: Path.glob silently swallows PermissionError."""
    if not root.exists():
        return f"Claude Code Ledger not found at {root}"
    if not root.is_dir():
        return f"Claude Code Ledger unreadable at {root} (not a directory)"
    if not os.access(str(root), os.R_OK | os.X_OK):
        return f"Claude Code Ledger unreadable at {root}"
    try:
        with os.scandir(root) as it:
            next(it, None)
    except OSError as e:
        return f"Claude Code Ledger unreadable at {root} ({type(e).__name__})"
    return None


def _ledger_files(root):
    """{sid: (path, mtime)} for every parent Ledger file `<root>/*/<sid>.jsonl`.
    Raises OSError only when the root itself cannot be listed."""
    found = {}
    with os.scandir(root) as projects:
        dirs = [p.path for p in projects if p.is_dir(follow_symlinks=False)]
    for d in dirs:
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            continue
        for f in entries:
            sid = f.name[:-len(".jsonl")] if f.name.endswith(".jsonl") else ""
            # a session id is a plain token; anything else is not a Ledger
            # parent and never reaches a path join, a terminal or a banner
            if not _SID.fullmatch(sid):
                continue
            try:
                if not f.is_file():
                    continue
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if sid not in found or mtime > found[sid][1]:
                found[sid] = (Path(f.path), mtime)
    return found


def _find_ledger(sid):
    """(path, mtime) of one session's parent Ledger file, newest wins."""
    if not isinstance(sid, str) or not _SID.fullmatch(sid):
        return None
    best = None
    try:
        with os.scandir(ledger_root()) as projects:
            dirs = [p.path for p in projects if p.is_dir(follow_symlinks=False)]
    except OSError:
        return None
    for d in dirs:
        p = Path(d) / f"{sid}.jsonl"
        try:
            if p.is_file():
                mtime = p.stat().st_mtime
                if best is None or mtime > best[1]:
                    best = (p, mtime)
        except OSError:
            continue
    return best


def _subagent_files(parent):
    base = parent.parent / parent.name[:-len(".jsonl")] / "subagents"
    out = []
    for dirpath, _dirs, files in os.walk(str(base)):
        out += [Path(dirpath) / f for f in sorted(files) if f.endswith(".jsonl")]
    return out


# --- Ledger reading (metadata only) -------------------------------------------

def _read(path, parent, calls, results):
    """Fold one Ledger file into `calls` {id: (ts, name)} and `results`
    {id: is_error}. For the parent file, also return its ordered event list
    [(kind, ts, value)] with kinds turn/mode/away/prompt, the first
    timestamp and the first cwd."""
    events, first_ts, cwd = [], None, None
    # An unopenable file raises: the caller lists the session as unreadable
    # rather than judging it on half its Ledger.
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            try:
                d = json.loads(raw)
            except Exception:  # noqa: BLE001 — garbage, truncated tail, or
                continue       # RecursionError from a deeply nested line
            if not isinstance(d, dict):
                continue
            try:
                first_ts, cwd = _fold(d, parent, calls, results, events, first_ts, cwd)
            except Exception:  # noqa: BLE001 — one hostile line never sinks a file
                continue
    return events, first_ts, cwd


def _fold(d, parent, calls, results, events, first_ts, cwd):
    """One parsed Ledger line into the accumulators; returns (first_ts, cwd).
    Reads only the PLAN.md metadata fields."""
    ts = _iso(d.get("timestamp"))
    typ = d.get("type")
    msg = d.get("message")
    blocks = msg.get("content") if isinstance(msg, dict) else None
    is_result = False
    if isinstance(blocks, list):
        for b in blocks:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "tool_use":
                i = b.get("id")
                if isinstance(i, str) and i and i not in calls:
                    calls[i] = (ts, _tool_name(b.get("name")))
            elif bt == "tool_result":
                is_result = True
                i = b.get("tool_use_id")
                if isinstance(i, str) and i:
                    results[i] = results.get(i, False) or b.get("is_error") is True
    if not parent:
        return first_ts, cwd
    if first_ts is None and ts is not None:
        first_ts = ts
    c = d.get("cwd")
    if cwd is None and isinstance(c, str) and c:
        cwd = _clean(c)
    pm = d.get("permissionMode")
    if isinstance(pm, str) and pm:
        events.append(("mode", ts, _tool_name(pm)))
    if typ == "system":
        st = d.get("subtype")
        if st == "stop_hook_summary":
            infos = d.get("hookInfos")
            w = isinstance(infos, list) and any(
                isinstance(h, dict) and isinstance(h.get("command"), str)
                and HOOK_MARK in h["command"] for h in infos)
            errs = d.get("hookErrors")
            try:
                e = bool(errs) and HOOK_MARK in json.dumps(errs)
            except Exception:  # noqa: BLE001 — unserializable / too deep
                e = False
            events.append(("turn", ts, (w, e)))
        elif st == "away_summary":
            events.append(("away", ts, None))
    elif typ == "user" and not is_result:
        events.append(("prompt", ts, None))
    return first_ts, cwd


def _store_ids(sid, sess_root):
    """(stored, {tool_use_id}, first id-row ts, meta cwd) from the hook record."""
    d = sess_root / store._safe_sid(sid)
    if not d.is_dir():
        return False, set(), None, ""
    ids, first = set(), None
    for ev in store.iter_events(sid):
        t = ev.get("tool_use_id")
        if isinstance(t, str) and t:
            ids.add(t)
            ts = ev.get("ts")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool) \
                    and (first is None or ts < first):
                first = float(ts)
    return True, ids, first, _clean(store.read_meta(sid).get("cwd"))


def _away(events, start):
    """An away_summary between `start` and the user's next prompt (end of
    Ledger if none), inclusive."""
    if start is None:
        return False
    nxt = None
    for kind, ts, _v in events:
        if kind == "prompt" and ts is not None and ts > start:
            nxt = ts
            break
    return any(kind == "away" and ts is not None and start <= ts
               and (nxt is None or ts <= nxt) for kind, ts, _v in events)


def _analyze(sid, path, mtime, sess_root):
    """Everything both tests know about one session."""
    calls, results = {}, {}
    events, first_ts, cwd = _read(path, True, calls, results)
    for sub in _subagent_files(path):
        _read(sub, False, calls, results)
    stored, ids, first_id_ts, meta_cwd = _store_ids(sid, sess_root)
    turns = [(pos, ts, v[0], v[1]) for pos, (k, ts, v) in enumerate(events) if k == "turn"]
    s = {"sid": sid, "first_ts": first_ts if first_ts is not None else mtime,
         "cwd": cwd or meta_cwd or "", "turns": len(turns),
         "witnessed": sum(1 for t in turns if t[2]),
         "erroring": [t[1] for t in turns if t[3]],
         "stored": stored, "comparable": False, "ledger_calls": len(calls),
         "checked": 0, "hooked": 0, "rejected": 0, "before_ids": 0, "missed": [],
         "record_stopped": [], "no_hooks": False, "judged": False}

    # Turn test: one record_stopped per gap — a witnessed turn W (erroring
    # turns count: the hook ran), then unhooked turns until the next
    # witnessed turn or the end.
    i = 0
    while i < len(turns):
        if turns[i][2] or i == 0 or not turns[i - 1][2]:
            i += 1
            continue
        _wpos, wts = turns[i - 1][0], turns[i - 1][1]
        upos, uts = turns[i][0], turns[i][1]
        j = i
        while j < len(turns) and not turns[j][2]:
            j += 1
        before, modes, cur = None, [], None
        for idx in range(upos):
            k, mts, v = events[idx]
            if k != "mode":
                continue
            if idx <= _wpos:
                before = cur = v
            elif v != cur:
                modes.append([v, mts])
                cur = v
        s["record_stopped"].append({
            "last_ts": wts, "first_ts": uts, "turns_after": j - i,
            "mode_before": before, "modes": modes, "away": _away(events, wts)})
        i = j

    # Call test. An erroring turn is not witnessed here: its calls belong to
    # the hook_erroring finding. Comparability is per call (R4.1): the id
    # era starts at the earliest Ledger call whose id the record carries;
    # earlier calls (e.g. a session resumed across a reinstall) are counted
    # as before-ids, never as missed. A record with no ids at all: not
    # comparable. A record with ids none of which match a Ledger call: the
    # era starts at its first id-bearing row.
    era = min((cts for cid, (cts, _n) in calls.items()
               if cid in ids and cts is not None), default=None)
    if era is None and ids:
        era = first_id_ts
    s["comparable"] = era is not None
    timed = sorted((ts, w and not e) for _p, ts, w, e in turns if ts is not None)
    tss = [t[0] for t in timed]
    for cid, (cts, name) in calls.items():
        if cid not in results:
            continue                                  # in flight
        if results[cid]:
            s["rejected"] += 1                        # rejected before running
            continue
        if cts is None:
            continue
        j = bisect.bisect_left(tss, cts)
        if j >= len(timed) or not timed[j][1]:
            continue                                  # turn not witnessed / not ended
        if not s["comparable"]:
            continue
        if cts < era:
            s["before_ids"] += 1                      # recorded before ids
            continue
        s["checked"] += 1
        if cid in ids:
            s["hooked"] += 1
        else:
            s["missed"].append({"tool": name, "call_ts": cts, "tool_use_id": cid[:ID_CAP],
                                "away": _away(events, cts)})
    s["missed"].sort(key=lambda m: m["call_ts"])

    # Never judged: nothing finished yet, or stored before its first
    # turn-end. Such a session neither finds nor breaks a stretch.
    has_work = s["turns"] >= 1 or any(c in results for c in calls)
    s["judged"] = has_work and not (stored and s["turns"] == 0)
    s["no_hooks"] = (s["judged"] and not s["record_stopped"] and not s["erroring"]
                     and (not stored or s["witnessed"] == 0))
    return s


# --- findings -----------------------------------------------------------------

def _stretch(kind, run):
    first = run[0]
    d = {"count": len(run), "session_start": first["first_ts"]}
    if kind == "hook_erroring":
        errs = sorted(t for s in run for t in s["erroring"] if t is not None)
        d["erroring_turns"] = sum(len(s["erroring"]) for s in run)
        d["first_error_ts"] = errs[0] if errs else None
    return {"kind": kind, "session_id": first["sid"],
            "sessions": [s["sid"] for s in run], "cwd": first["cwd"],
            "ts": first["first_ts"], "away": False,
            "key": f"{kind}|{first['sid']}", "detail": d}


def _findings(sessions):
    """Sessions ordered by first Ledger timestamp -> findings ordered by ts.
    Consecutive no_hooks / hook_erroring sessions roll into one stretch."""
    out, runs = [], {k: [] for k in STRETCH_KINDS}

    def close(kind):
        if runs[kind]:
            out.append(_stretch(kind, runs[kind]))
            runs[kind] = []

    for s in sessions:
        if not s["judged"]:
            continue                    # never judged: does not break a stretch
        for kind, hit in (("no_hooks", s["no_hooks"]), ("hook_erroring", bool(s["erroring"]))):
            if hit:
                runs[kind].append(s)
            else:
                close(kind)
        for rs in s["record_stopped"]:
            d = {k: rs[k] for k in ("last_ts", "first_ts", "turns_after", "mode_before", "modes")}
            d["session_start"] = s["first_ts"]
            out.append({"kind": "record_stopped", "session_id": s["sid"],
                        "sessions": [s["sid"]], "cwd": s["cwd"], "ts": rs["last_ts"],
                        "away": rs["away"], "key": f"record_stopped|{s['sid']}|{rs['last_ts']}",
                        "detail": d})
        for m in s["missed"]:
            out.append({"kind": "missed_call", "session_id": s["sid"],
                        "sessions": [s["sid"]], "cwd": s["cwd"], "ts": m["call_ts"],
                        "away": m["away"],
                        "key": f"missed_call|{s['sid']}|{m['tool_use_id']}",
                        "detail": {"tool": m["tool"], "call_ts": m["call_ts"],
                                   "tool_use_id": m["tool_use_id"],
                                   "session_start": s["first_ts"]}})
    for kind in STRETCH_KINDS:
        close(kind)
    out.sort(key=lambda f: f["ts"] if f["ts"] is not None else 0.0)
    return out


def _sessions(since_ts=None, ids=None):
    """(analyzed sessions ordered by first timestamp, unreadable sids, error)."""
    root = ledger_root()
    err = _probe_root(root)
    if err:
        return [], [], err
    sess_root = store.base_dir() / "sessions"
    if not sess_root.is_dir():
        return [], [], f"no llmsnitch store at {sess_root}"
    try:
        files = _ledger_files(root)
    except OSError as e:
        return [], [], f"Claude Code Ledger unreadable at {root} ({type(e).__name__})"
    want = set(ids) if ids is not None else None
    out, unreadable = [], []
    for sid, (path, mtime) in files.items():
        if want is not None and sid not in want:
            continue
        if since_ts is not None and mtime < since_ts:
            continue
        try:
            out.append(_analyze(sid, path, mtime, sess_root))
        except Exception:  # noqa: BLE001 — never sinks the run, never hidden
            unreadable.append(sid)
    out.sort(key=lambda s: (s["first_ts"], s["sid"]))
    return out, sorted(unreadable), None


def collect(since_ts=None, ids=None, now=None):
    """The witness report. `now` is accepted for callers that pin time; the
    window is the absolute `since_ts`. Never raises."""
    rep = {"sessions": 0, "turns": 0, "calls": 0, "not_comparable": [],
           "unreadable": [], "findings": [], "error": None}
    try:
        sessions, unreadable, err = _sessions(since_ts, ids)
        if err:
            rep["error"] = err
            return rep
        rep["unreadable"] = unreadable
        rep["sessions"] = len(sessions) + len(unreadable)
        rep["turns"] = sum(s["turns"] for s in sessions)
        rep["calls"] = sum(s["checked"] for s in sessions)
        rep["not_comparable"] = [s["sid"] for s in sessions if s["stored"]
                                 and s["ledger_calls"] >= 1 and not s["comparable"]]
        rep["findings"] = _findings(sessions)
    except Exception as e:  # noqa: BLE001 — never raises; type only, no content
        rep["error"] = f"witness failed ({type(e).__name__})"
    return rep


# --- rendering ----------------------------------------------------------------

def _away_sfx(f):
    return " · while you were away" if f.get("away") else ""


def _finding_lines(f):
    d, kind, pfx = f["detail"], f["kind"], f["session_id"][:8]
    cwd = _tilde(f["cwd"]) if f["cwd"] else "?"
    if kind in STRETCH_KINDS:
        label = "no hooks since" if kind == "no_hooks" else "hook erroring since"
        lines = [f"  {label} {_ymdhm(d['session_start'])}   "
                 f"{d['count']} session(s), first {pfx}  {cwd}"]
        if kind == "hook_erroring":
            lines.append(f"    {d['erroring_turns']} erroring turn(s), first at "
                         f"{_ymdhm(d['first_error_ts'])}")
        lines.append("    → " + ACTIONS[kind])
        return lines
    lines = [f"  {LABELS[kind]:<24} {pfx}  {_ymdhm(d['session_start'])}  {cwd}"]
    if kind == "record_stopped":
        det = [f"    last turn with the hook {_hm(d['last_ts'])} · first without "
               f"{_hm(d['first_ts'])} · {d['turns_after']} turns after"]
        if d["modes"]:
            chain = " → ".join(f"{m} at {_hm(t)}" for m, t in d["modes"])
            det.append(f"    permission mode {d['mode_before'] or '?'} → {chain}")
        det[-1] += _away_sfx(f)
        lines += det
        lines.append("    → " + ACTIONS[kind].format(hm=_hm(d["last_ts"])))
    else:
        lines.append(f"    {d['tool']} at {_hms(d['call_ts'])} has no hook event; "
                     f"the Stop hook ran that turn{_away_sfx(f)}")
        lines.append("    → " + ACTIONS[kind].format(pfx=pfx))
    return lines


def _render(rep, out):
    if rep["error"]:
        out.write(f"[ERROR] witness: {rep['error']}\n")
        return 2
    fs, nc = rep["findings"], len(rep["not_comparable"])
    nu = len(rep.get("unreadable") or [])
    unreadable = f"  unreadable: {nu:,} session(s)\n" if nu else ""
    if not fs:
        paren = f" ({nc:,} not comparable for the call test)" if nc else ""
        tag = "[ERROR]" if nu else "[OK]"
        out.write(f"{tag} {rep['sessions']:,} session(s) witnessed: {rep['turns']:,} turns, "
                  f"{rep['calls']:,} calls{paren}, build {llmsnitch.build_id()}\n{unreadable}")
        return 2 if nu else 0
    out.write(f"[BREACH] {len(fs):,} Unwitnessed work finding(s) in "
              f"{rep['sessions']:,} Claude Code session(s), build {llmsnitch.build_id()}\n")
    for f in fs:
        out.write("\n" + "\n".join(_finding_lines(f)) + "\n")
    if nc:
        out.write(f"\n  call test not comparable: {nc:,} session(s) recorded before "
                  "tool_use_id capture\n")
    if nu:
        out.write("\n" + unreadable)
    return 1


def _resolve(tokens, out):
    """Full sids for the ID arguments, or None after writing an error."""
    sids = []
    files = None
    for tok in tokens:
        sid = None
        if (store.base_dir() / "sessions").is_dir():
            try:
                sid = store.resolve_session(tok)
            except store.AmbiguousSession as e:
                out.write(f"[ERROR] ambiguous id {tok!r}: {len(e.candidates)} sessions match\n")
                return None
        if sid is None:
            if files is None:
                try:
                    files = _ledger_files(ledger_root())
                except OSError:
                    files = {}
            m = [s for s in files if s == tok] or [s for s in files if s.startswith(tok)]
            if len(m) > 1:
                out.write(f"[ERROR] ambiguous id {tok!r}: {len(m)} sessions match\n")
                return None
            sid = m[0] if m else None
        if sid is None:
            out.write(f"[ERROR] no session matches {tok!r}\n")
            return None
        sids.append(sid)
    return sids


def cmd_witness(argv, out):
    """`llmsnitch witness [--since Nh|Nd] [ID ...]` — exit 0 clean, 1 any
    finding, 2 operational. Default window 7d; with IDs and no --since, the
    named sessions are checked whatever their age."""
    window, tokens, i = None, [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--since":
            i += 1
            window = store.parse_since(argv[i] if i < len(argv) else None)
            if window is None:
                out.write("[ERROR] --since: expected NNh or NNd\n")
                return 2
        elif a.startswith("-"):
            out.write(f"[ERROR] unknown argument {a!r}\n")
            return 2
        else:
            tokens.append(a)
        i += 1
    err = _probe_root(ledger_root())
    if err:
        out.write(f"[ERROR] witness: {err}\n")
        return 2
    ids, gone = None, []
    if tokens:
        ids = _resolve(tokens, out)
        if ids is None:
            return 2
        gone = [s for s in ids if _find_ledger(s) is None]
        ids = [s for s in ids if s not in gone]
        if not ids:
            for s in gone:
                out.write(f"[OK] Ledger gone for {s[:8]} (older than ~30 days)\n")
            return 0
    elif window is None:
        window = DEFAULT_WINDOW
    since = time.time() - window if window is not None else None
    rc = _render(collect(since_ts=since, ids=ids), out)
    for s in gone:
        out.write(f"  Ledger gone for {s[:8]} (older than ~30 days)\n")
    return rc


def patrol(out):
    """The daily patrol's witness pass: 7d, rendered, routed. Never raises."""
    try:
        rep = collect(since_ts=time.time() - DEFAULT_WINDOW)
        rc = _render(rep, out)
        if rc == 1:
            route(rep["findings"])
        return rc
    except Exception as e:  # noqa: BLE001
        try:
            out.write(f"[ERROR] witness: patrol failed ({type(e).__name__})\n")
        except Exception:  # noqa: BLE001
            pass
        return 2


# --- show / recap lines -------------------------------------------------------

def _one(sid):
    """The analyzed session for a store sid, or None when its Ledger is gone."""
    hit = _find_ledger(sid)
    if hit is None:
        return None
    return _analyze(sid, hit[0], hit[1], store.base_dir() / "sessions")


def session_line(sid):
    try:
        s = _one(sid)
        if s is None:
            return "witness   Ledger gone (older than ~30 days)"
        line = f"witness   {s['witnessed']}/{s['turns']} turns with the hook · "
        if not s["comparable"] and s["ledger_calls"]:
            return line + "calls not comparable (recorded before ids)"
        line += f"{s['hooked']}/{s['checked']} calls hooked"
        notes = []
        if s["before_ids"]:                           # partly comparable (R4.1)
            notes.append(f"{s['before_ids']} before ids")
        if s["rejected"]:
            notes.append(f"{s['rejected']} rejected before running")
        return line + (f" ({', '.join(notes)})" if notes else "")
    except Exception as e:  # noqa: BLE001
        return f"witness   unavailable ({type(e).__name__})"


def recap_line(sid):
    try:
        s = _one(sid)
        if s is None:
            return None
        tail = f" — llmsnitch witness {sid[:8]}"
        if s["record_stopped"]:
            rs = s["record_stopped"][0]                   # the first gap
            return (f"unwitnessed: record stopped at {_hm(rs['last_ts'])}, "
                    f"{rs['turns_after']} turns after{tail}")
        if s["erroring"]:
            errs = [t for t in s["erroring"] if t is not None]
            at = _hm(min(errs)) if errs else "?"
            return f"unwitnessed: llmsnitch hook erroring at {at}{tail}"
        if s["no_hooks"]:
            return f"unwitnessed: no turn ended with the hook{tail}"
        if s["missed"]:
            return f"unwitnessed: {len(s['missed'])} missed call(s){tail}"
        return None
    except Exception:  # noqa: BLE001
        return None


# --- notify routing -----------------------------------------------------------

def _subject(f):
    pfx, cwd = f["session_id"][:8], _tilde(f["cwd"]) if f["cwd"] else "?"
    d = f["detail"]
    if f["kind"] in STRETCH_KINDS:
        label = "no hooks since" if f["kind"] == "no_hooks" else "hook erroring since"
        return (f"{label} {_ymdhm(d['session_start'])}: {d['count']} session(s), "
                f"first {pfx} {cwd}")
    away = " (while you were away)" if f.get("away") else ""
    return f"{LABELS[f['kind']]} {pfx} {cwd} {_ymdhm(f['ts'])}{away}"


def _fingerprint(f):
    return str(len(f["sessions"])) if f["kind"] in STRETCH_KINDS else "1"


def _state_path():
    return store.base_dir() / STATE_FILE


def _load_state():
    """(routed {key: fingerprint}, stretches {stretch key: [sid]})."""
    try:
        raw = json.loads(_state_path().read_text())
    except Exception:  # noqa: BLE001 — missing, corrupt, too deep: start empty
        return {}, {}
    if not isinstance(raw, dict):
        return {}, {}
    r, st = raw.get("routed"), raw.get("stretches")
    routed = {k: v for k, v in r.items() if isinstance(k, str)} if isinstance(r, dict) else {}
    stretches = {k: [x for x in v if isinstance(x, str)] for k, v in st.items()
                 if isinstance(k, str) and isinstance(v, list)} if isinstance(st, dict) else {}
    return routed, stretches


def _save_state(routed, stretches):
    p = _state_path()
    store._mkdir_private(p.parent)
    tmp = p.with_name(p.name + ".tmp")
    fd = store._open_private(tmp, os.O_WRONLY | os.O_TRUNC)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps({"routed": routed, "stretches": stretches},
                            indent=1, sort_keys=True))
    store._chmod_private(tmp)
    os.replace(str(tmp), str(p))
    store._chmod_private(p)


def _stretch_decision(f, routed, stretches):
    """(record_only, state key) for a stretch finding, or None to skip.
    A stretch sharing any session with a routed stretch of its kind IS that
    stretch — its key survives the first session ageing out of the window.
    Only sessions it has not seen before make a record_only row."""
    sids = f["sessions"]
    match = f["key"] if f["key"] in stretches else next(
        (k for k, known in stretches.items()
         if k.startswith(f["kind"] + "|") and set(known) & set(sids)), None)
    if match is None:
        prev = routed.get(f["key"])
        if prev is None:
            stretches[f["key"]] = list(sids)
            return False, f["key"]
        stretches[f["key"]] = list(sids)        # routed before session lists were kept
        return (True, f["key"]) if prev != _fingerprint(f) else None
    known = stretches[match]
    new = [x for x in sids if x not in known]
    if not new:
        return None
    stretches[match] = known + new
    return True, match


def route(findings):
    """One notify row per new finding; a grown stretch is record_only.
    Dedupe across runs lives in witness-state.json. False when the notify
    layer is unavailable. Never raises."""
    try:
        from fs_coil import notify as fs_notify
    except Exception:  # noqa: BLE001
        return False
    try:
        routed, stretches = _load_state()
        before = json.dumps([routed, stretches], sort_keys=True)
        for f in findings or []:
            if f["kind"] in STRETCH_KINDS:
                dec = _stretch_decision(f, routed, stretches)
                if dec is None:
                    continue
                record_only, key = dec
                fp = str(len(stretches[key]))
            else:
                key, fp = f["key"], _fingerprint(f)
                if key in routed:
                    continue
                record_only = False
            fs_notify.notify("hook-witness", "unwitnessed_work", _subject(f),
                             actor_bucket=f"claude-code:{f['session_id'][:8]}",
                             record_only=record_only)
            routed[key] = fp
        if json.dumps([routed, stretches], sort_keys=True) != before:
            _save_state(routed, stretches)
        return True
    except Exception:  # noqa: BLE001
        return False
