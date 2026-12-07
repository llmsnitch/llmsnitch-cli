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

from . import store

HOOK_MARK = "llmsnitch hook "
DEFAULT_WINDOW = 7 * 86400
STATE_FILE = "witness-state.json"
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
    if not root.is_dir():
        return f"Claude Code Ledger not found at {root}"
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
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return events, first_ts, cwd
    with f:
        for raw in f:
            try:
                d = json.loads(raw)
            except ValueError:
                continue                      # truncated tail, garbage line
            if not isinstance(d, dict):
                continue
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
                continue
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
                    except (TypeError, ValueError):
                        e = False
                    events.append(("turn", ts, (w, e)))
                elif st == "away_summary":
                    events.append(("away", ts, None))
            elif typ == "user" and not is_result:
                events.append(("prompt", ts, None))
    return events, first_ts, cwd


def _store_ids(sid, sess_root):
    """(stored, {tool_use_id}, meta cwd) from the hook record."""
    d = sess_root / store._safe_sid(sid)
    if not d.is_dir():
        return False, set(), ""
    ids = set()
    for ev in store.iter_events(sid):
        t = ev.get("tool_use_id")
        if isinstance(t, str) and t:
            ids.add(t)
    return True, ids, _clean(store.read_meta(sid).get("cwd"))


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
    stored, ids, meta_cwd = _store_ids(sid, sess_root)
    turns = [(pos, ts, v[0], v[1]) for pos, (k, ts, v) in enumerate(events) if k == "turn"]
    s = {"sid": sid, "first_ts": first_ts if first_ts is not None else mtime,
         "cwd": cwd or meta_cwd or "", "turns": len(turns),
         "witnessed": sum(1 for t in turns if t[2]),
         "erroring": [t[1] for t in turns if t[3]],
         "stored": stored, "comparable": bool(ids), "ledger_calls": len(calls),
         "checked": 0, "hooked": 0, "rejected": 0, "missed": [],
         "record_stopped": None, "no_hooks": False}

    # Turn test: a witnessed turn W, then an unhooked turn U.
    last_w = None
    for i, (pos, ts, w, _e) in enumerate(turns):
        if w:
            last_w = (i, pos, ts)
        elif last_w is not None:
            wi, wpos, wts = last_w
            before, modes, cur = None, [], None
            for idx in range(pos):
                k, mts, v = events[idx]
                if k != "mode":
                    continue
                if idx <= wpos:
                    before = v
                    cur = v
                elif v != cur:
                    modes.append([v, mts])
                    cur = v
            s["record_stopped"] = {
                "last_ts": wts, "first_ts": ts,
                "turns_after": sum(1 for t in turns[wi + 1:] if not t[2]),
                "mode_before": before, "modes": modes,
                "away": _away(events, wts)}
            break

    # Call test.
    timed = sorted((ts, w) for _p, ts, w, _e in turns if ts is not None)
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
        s["checked"] += 1
        if cid in ids:
            s["hooked"] += 1
        else:
            s["missed"].append({"tool": name, "call_ts": cts, "tool_use_id": cid,
                                "away": _away(events, cts)})
    s["missed"].sort(key=lambda m: m["call_ts"])

    has_work = s["turns"] >= 1 or any(c in results for c in calls)
    s["no_hooks"] = (s["record_stopped"] is None and has_work and (
        not stored or (s["turns"] >= 1 and s["witnessed"] == 0)))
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
        for kind, hit in (("no_hooks", s["no_hooks"]), ("hook_erroring", bool(s["erroring"]))):
            if hit:
                runs[kind].append(s)
            else:
                close(kind)
        rs = s["record_stopped"]
        if rs:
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
    """(analyzed sessions ordered by first timestamp, error)."""
    root = ledger_root()
    err = _probe_root(root)
    if err:
        return [], err
    sess_root = store.base_dir() / "sessions"
    if not sess_root.is_dir():
        return [], f"no llmsnitch store at {sess_root}"
    try:
        files = _ledger_files(root)
    except OSError as e:
        return [], f"Claude Code Ledger unreadable at {root} ({type(e).__name__})"
    want = set(ids) if ids is not None else None
    out = []
    for sid, (path, mtime) in files.items():
        if want is not None and sid not in want:
            continue
        if since_ts is not None and mtime < since_ts:
            continue
        try:
            out.append(_analyze(sid, path, mtime, sess_root))
        except Exception:  # noqa: BLE001 — one odd Ledger never sinks the run
            continue
    out.sort(key=lambda s: (s["first_ts"], s["sid"]))
    return out, None


def collect(since_ts=None, ids=None, now=None):
    """The witness report. `now` is accepted for callers that pin time; the
    window is the absolute `since_ts`. Never raises."""
    rep = {"sessions": 0, "turns": 0, "calls": 0, "not_comparable": [],
           "findings": [], "error": None}
    try:
        sessions, err = _sessions(since_ts, ids)
        if err:
            rep["error"] = err
            return rep
        rep["sessions"] = len(sessions)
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
    if not fs:
        paren = f" ({nc:,} not comparable for the call test)" if nc else ""
        out.write(f"[OK] {rep['sessions']:,} session(s) witnessed: {rep['turns']:,} turns, "
                  f"{rep['calls']:,} calls{paren}\n")
        return 0
    out.write(f"[BREACH] {len(fs):,} Unwitnessed work finding(s) in "
              f"{rep['sessions']:,} Claude Code session(s)\n")
    for f in fs:
        out.write("\n" + "\n".join(_finding_lines(f)) + "\n")
    if nc:
        out.write(f"\n  call test not comparable: {nc:,} session(s) recorded before "
                  "tool_use_id capture\n")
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
    ids = None
    if tokens:
        ids = _resolve(tokens, out)
        if ids is None:
            return 2
    elif window is None:
        window = DEFAULT_WINDOW
    since = time.time() - window if window is not None else None
    return _render(collect(since_ts=since, ids=ids), out)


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
        if s["rejected"]:
            line += f" ({s['rejected']} rejected before running)"
        return line
    except Exception as e:  # noqa: BLE001
        return f"witness   unavailable ({type(e).__name__})"


def recap_line(sid):
    try:
        s = _one(sid)
        if s is None:
            return None
        tail = f" — llmsnitch witness {sid[:8]}"
        rs = s["record_stopped"]
        if rs:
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
    try:
        raw = json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}
    r = raw.get("routed") if isinstance(raw, dict) else None
    return {k: v for k, v in r.items() if isinstance(k, str)} if isinstance(r, dict) else {}


def _save_state(routed):
    p = _state_path()
    store._mkdir_private(p.parent)
    tmp = p.with_name(p.name + ".tmp")
    fd = store._open_private(tmp, os.O_WRONLY | os.O_TRUNC)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps({"routed": routed}, indent=1, sort_keys=True))
    store._chmod_private(tmp)
    os.replace(str(tmp), str(p))
    store._chmod_private(p)


def route(findings):
    """One notify row per new finding; a grown stretch is record_only.
    Dedupe across runs lives in witness-state.json. False when the notify
    layer is unavailable. Never raises."""
    try:
        from fs_coil import notify as fs_notify
    except Exception:  # noqa: BLE001
        return False
    try:
        routed = _load_state()
        changed = False
        for f in findings or []:
            key, fp = f["key"], _fingerprint(f)
            prev = routed.get(key)
            if prev is None:
                record_only = False
            elif f["kind"] in STRETCH_KINDS and prev != fp:
                record_only = True
            else:
                continue
            fs_notify.notify("hook-witness", "unwitnessed_work", _subject(f),
                             actor_bucket=f"claude-code:{f['session_id'][:8]}",
                             record_only=record_only)
            routed[key] = fp
            changed = True
        if changed:
            _save_state(routed)
        return True
    except Exception:  # noqa: BLE001
        return False
