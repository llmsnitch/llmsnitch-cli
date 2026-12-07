"""Recap surface: agent activity summary over a time window.

Usage: llmsnitch recap [--since N(h|d)] [ID-or-prefix ...]
Exit: 0 (recap is read-side; it never "breaches").
"""

import os
import re
import time

from . import rules, store, witness
from .cli import _fmt_ts, _unique_prefix


_DEFAULT_WINDOW = 12 * 3600  # seconds

_COMMIT_RE = re.compile(r"(?:^|[;&|()\n])[^\S\n]*git(?:\s+-C\s+\S+)?\s+commit\b")

_PUSH_RE = re.compile(r"(?:^|[;&|()\n])[^\S\n]*git(?:\s+-C\s+\S+)?\s+push\b([^\n;&|]*)")

_PR_RE = re.compile(r"(?:^|[;&|()\n])[^\S\n]*gh\s+pr\s+create\b")

_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})

_TMP_PREFIXES = ("/tmp/", "/private/tmp/", "/var/folders/")

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_REDIR_RE = re.compile(r"\d*[<>]")


def _strip_ctrl(s):
    return _CTRL_RE.sub("", str(s))


def _is_tmp(path):
    td = os.environ.get("TMPDIR", "")
    if td and path.startswith(td.rstrip("/") + "/"):
        return True
    return any(path.startswith(p) for p in _TMP_PREFIXES)


def _push_spec(tail):
    """'remote refspec' from text after 'git push', flags (starting with -) dropped."""
    tokens = [t for t in tail.split() if not t.startswith("-") and not _REDIR_RE.match(t)]
    return " ".join(tokens)


def collect(since_ts, now=None, ids=None, config_path=None):
    """Return recap dicts for sessions with ≥1 event at ts >= since_ts.

    ids: if given, exactly those (already-resolved) session ids are used;
         since_ts still clips which events are counted within each session.
    Returns list sorted newest-first by started_at.
    """
    if now is None:
        now = time.time()

    loaded_rules = rules.load_rules(config_path)
    sessions = [(sid, 0) for sid in ids] if ids is not None else store.list_sessions()

    result = []
    for sid, _start in sessions:
        all_evs = list(store.iter_events(sid))
        window = [e for e in all_evs if (e.get("ts") or 0) >= since_ts]
        if not window:
            continue

        outcome_of = rules.outcomes(window)
        meta = store.read_meta(sid)
        cwd = meta.get("cwd", "") or ""

        tool_calls = 0
        errors = 0
        denied = 0
        commits = 0
        pushes = []
        prs = 0
        files_seen = set()
        agents = {}

        for ev in window:
            etype = ev.get("event", "")
            tool = ev.get("tool", "")

            if etype == "PostToolUse":
                tool_calls += 1
            elif etype == "PostToolUseFailure":
                tool_calls += 1
                if ev.get("error"):
                    errors += 1
            elif etype == "PermissionDenied":
                denied += 1
            elif etype == "PreToolUse":
                # A PreToolUse without a paired outcome counts as 'unknown' — it may
                # have run in a session recorded before tool_use_id pairing existed.
                tid = ev.get("tool_use_id")
                oc = outcome_of[tid][0] if tid in outcome_of else "unknown"
                inp = ev.get("input") or {}

                if tool == "Bash":
                    cmd = str(inp.get("command", ""))
                    if oc in ("ran", "unknown"):
                        commits += len(_COMMIT_RE.findall(cmd))
                        for m in _PUSH_RE.finditer(cmd):
                            pushes.append(_push_spec(m.group(1)))
                        prs += len(_PR_RE.findall(cmd))
                elif tool in _WRITE_TOOLS and oc in ("ran", "unknown"):
                    fp = inp.get("file_path")
                    if fp:
                        files_seen.add(str(fp))
                elif tool in ("Agent", "Task"):
                    at = inp.get("subagent_type")
                    if at:
                        agents[at] = agents.get(at, 0) + 1

        cwd_pfx = cwd.rstrip("/") + "/" if cwd else None
        outside = sorted(
            p for p in files_seen
            if not _is_tmp(p)
            and (cwd_pfx is None or not p.startswith(cwd_pfx))
        )

        stamps = [e["ts"] for e in window if isinstance(e.get("ts"), (int, float))]
        result.append({
            "session_id": sid,
            "first_ts": min(stamps) if stamps else None,
            "harness": meta.get("harness", "claude-code"),
            "cwd": cwd,
            "started_at": meta.get("started_at"),
            "tool_calls": tool_calls,
            "errors": errors,
            "denied": denied,
            "commits": commits,
            "pushes": pushes,
            "prs": prs,
            "files_written": len(files_seen),
            "outside_writes": outside,
            "agents": agents,
            "breaches": rules.check_events(loaded_rules, window),
        })

    result.sort(key=lambda r: (r.get("started_at") or 0), reverse=True)
    return result


def cmd_recap(argv, out, config_path=None):
    """Entry point for `llmsnitch recap`. Returns exit code."""
    since_secs = _DEFAULT_WINDOW
    explicit_since = False
    id_args = []

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--since":
            i += 1
            since_secs = store.parse_since(argv[i] if i < len(argv) else None)
            if since_secs is None:
                out.write("[ERROR] --since: expected NNh or NNd\n")
                return 2
            explicit_since = True
        elif arg.startswith("-"):
            out.write(f"[ERROR] unknown argument {arg!r}\n")
            return 2
        else:
            id_args.append(arg)
        i += 1

    now = time.time()
    resolved_ids = None

    if id_args:
        resolved_ids = []
        for token in id_args:
            try:
                sid = store.resolve_session(token)
            except store.AmbiguousSession as e:
                cands = ", ".join(e.candidates[:5])
                out.write(
                    f"[ERROR] ambiguous id {token}: {len(e.candidates)} sessions match"
                    f" — {cands}\n"
                )
                return 2
            if sid is None:
                out.write(f"[ERROR] no such session: {token}\n")
                return 2
            resolved_ids.append(sid)

    if resolved_ids is not None and not explicit_since:
        since_ts = 0
    else:
        since_ts = now - since_secs

    rows = collect(since_ts, now=now, ids=resolved_ids, config_path=config_path)

    if not rows:
        out.write(f"[OK] no agent activity since {_fmt_ts(since_ts)}\n")
        return 0

    all_sids = [r["session_id"] for r in rows]

    tot_commits = tot_pushes = tot_prs = tot_breaches = 0

    for r in rows:
        sid = r["session_id"]
        pfx = _unique_prefix(sid, all_sids)
        out.write(
            f"== {pfx}  {r['harness']}  {_fmt_ts(r['started_at'])}"
            f"  {_strip_ctrl(r['cwd'])} ==\n"
        )

        if r["tool_calls"] or r["errors"] or r["denied"]:
            out.write(
                f"tools {r['tool_calls']} calls, {r['errors']} errors,"
                f" {r['denied']} denied\n"
            )

        if r["commits"]:
            out.write(f"commits {r['commits']}\n")

        if r["pushes"]:
            out.write("pushes " + ", ".join(_strip_ctrl(p) for p in r["pushes"]) + "\n")

        if r["prs"]:
            out.write(f"PRs {r['prs']}\n")

        fw = r["files_written"]
        if fw:
            ow = r["outside_writes"]
            line = f"files written {fw}"
            if ow:
                shown = ow[:5]
                extra = len(ow) - len(shown)
                line += " (" + ", ".join(_strip_ctrl(p) for p in shown)
                if extra:
                    line += f", +{extra} more"
                line += ")"
            out.write(line + "\n")

        if r["agents"]:
            parts = ", ".join(f"{k}×{v}" for k, v in sorted(r["agents"].items()))
            out.write(f"subagents {parts}\n")

        breaches = r["breaches"]
        if breaches:
            for b in breaches[:5]:
                ex = _strip_ctrl(b.get("excerpt", ""))[:100]
                out.write(f"[{b['severity'].upper()}] {b['rule']} {b['outcome']} {ex}\n")
            extra_b = len(breaches) - 5
            if extra_b > 0:
                out.write(f"+{extra_b} more breaches\n")

        if r["harness"] == "claude-code":
            wline = witness.recap_line(sid)
            if wline is not None:
                out.write(wline + "\n")

        tot_commits += r["commits"]
        tot_pushes += len(r["pushes"])
        tot_prs += r["prs"]
        tot_breaches += len(breaches)

    out.write(
        f"\n{len(rows)} session(s), {tot_commits} commits, {tot_pushes} pushes,"
        f" {tot_prs} PRs, {tot_breaches} breach(es)\n"
    )
    firsts = [r["first_ts"] for r in rows
              if r["harness"] == "claude-code" and r["first_ts"] is not None]
    for line in store.partial_lines(store.capture_starts(), ("whole strings",),
                                    min(firsts) if firsts else None):
        out.write(line + "\n")
    return 0
