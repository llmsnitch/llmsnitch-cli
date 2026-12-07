"""llmsnitch CLI.

  llmsnitch setup [--write]   print/install Claude Code hook config
  llmsnitch list [--since Nh|Nd] [--harness NAME]
                              recorded sessions, newest first
  llmsnitch show <id|prefix>  one session: aggregates + recent events
  llmsnitch check             fail-rate/health gate (exit 0/1/2)
  llmsnitch scan [ROOT ...]   config audit over agent artifacts (exit 0/1/2);
                              --waive RULE_ID ARTIFACT --reason TEXT adds a waiver
                              (ARTIFACT may be an fnmatch glob — quote it; * crosses /)
  llmsnitch depaudit          intakes x bulletin dep audit (exit 0/1/2);
                              --waive ID PACKAGE --reason TEXT adds a waiver
  llmsnitch bulletin refresh  fetch the bulletin now (the patrol does this weekly)
  llmsnitch patrol [--write]  print/install the daily scan LaunchAgent
  llmsnitch ingest            sweep harness ledgers (also runs lazily
                              before list/show/check)
  llmsnitch recap [--since Nh|Nd] [ID ...]
                              what agents did in a window (default 12h)
  llmsnitch rules [--since Nh|Nd] [--list]
                              house-rule breaches (default 7d; exit 0/1/2)
  llmsnitch witness [--since Nh|Nd] [ID ...]
                              Unwitnessed work: Ledger vs hook record (default 7d; exit 0/1/2)
  llmsnitch journal export    seal the hook-recorded Record and print a head
                              to copy off this machine
  llmsnitch journal verify HEAD
                              check the Record against a head you hold (exit 0/1/2)
  llmsnitch hook <event>      internal — invoked by Claude Code hooks
"""

import sys
import time
from datetime import datetime

import llmsnitch

from . import __version__, gate, hook, scan, setup_cmd, store


def _unique_prefix(sid, all_sids):
    """Shortest prefix of sid that is unique in all_sids; minimum 8 chars
    or the full sid when it is shorter than 8."""
    min_len = min(8, len(sid))
    for length in range(min_len, len(sid) + 1):
        prefix = sid[:length]
        if sum(1 for s in all_sids if s.startswith(prefix)) == 1:
            return prefix
    return sid  # full id (happens when sid is a prefix of another sid)


def _fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def cmd_list(out, argv=()):
    since_secs = None
    harness_filter = None
    argv = list(argv)
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--since" and i + 1 < len(argv):
            since_secs = store.parse_since(argv[i + 1])
            if since_secs is None:
                out.write(f"[ERROR] --since: expected NNh or NNd, got {argv[i + 1]!r}\n")
                return 2
            i += 2
        elif arg == "--harness" and i + 1 < len(argv):
            harness_filter = argv[i + 1]
            i += 2
        else:
            out.write(f"[ERROR] unknown list option: {arg!r}\n")
            return 2

    all_rows = store.list_sessions()  # [(sid, start_ts)] newest-first
    if not all_rows:
        out.write("no sessions recorded yet — run `llmsnitch setup`\n")
        return 0

    all_sids = [sid for sid, _ in all_rows]
    # Compute unique display prefixes across ALL sessions (not just filtered).
    prefixes = {sid: _unique_prefix(sid, all_sids) for sid in all_sids}

    # Filter by --since using the start_ts already in all_rows.
    if since_secs is not None:
        cutoff = time.time() - since_secs
        shown = [(sid, ts) for sid, ts in all_rows if ts >= cutoff]
    else:
        shown = all_rows

    # Build summary rows; apply --harness filter.
    summaries = []
    for sid, _ in shown:
        s = store.summarize(sid)
        if harness_filter is not None and s["harness"] != harness_filter:
            continue
        summaries.append((sid, s))

    if not summaries:
        out.write("no sessions match the filter\n")
        return 0

    id_col_w = max(max(len(prefixes[sid]) for sid, _ in summaries), 2)
    observed = store.observed_counters()

    out.write(f"{'ID':<{id_col_w}} {'HARNESS':<12} {'FIRST EVENT':<17} {'TOOLS':>5} {'ERR':>4} "
              f"{'HEALTH':>6} ENDED\n")
    for sid, s in summaries:
        h = gate.health(s["tool_calls"], s["errors"])
        pfx = prefixes[sid]
        err = s["errors"] if observed[s["harness"]]["errors"] else "-"
        out.write(f"{pfx:<{id_col_w}} {s['harness'][:12]:<12} {_fmt_ts(s['started_at']):<17} "
                  f"{s['tool_calls']:>5} {err:>4} {h:>6}  "
                  f"{'yes' if s['ended'] else 'live'}\n")
    return 0


def cmd_show(token, out):
    try:
        sid = store.resolve_session(token)
    except store.AmbiguousSession as e:
        cands = e.candidates[:5]
        out.write(f"[ERROR] ambiguous id {token}: {len(e.candidates)} sessions match"
                  f" — {', '.join(cands)}\n")
        return 2
    if sid is None:
        out.write(f"[ERROR] no such session: {token}\n")
        return 2
    s = store.summarize(sid)
    observed = store.observed_counters()
    seen = observed[s["harness"]]
    errors = f"{s['errors']} errors" if seen["errors"] else "errors not observed"
    out.write(f"session   {s['session_id']}\n"
              f"harness   {s['harness']}\n"
              f"first event {_fmt_ts(s['started_at'])}   "
              f"duration {s['duration_s']}s   ended: {s['ended']}\n"
              f"tools     {s['tool_calls']} calls, {errors}, "
              f"health {gate.health(s['tool_calls'], s['errors'])}\n")
    if s["harness"] == "claude-code":
        from . import witness
        out.write(witness.session_line(sid) + "\n")
    builds = store.session_builds(store.read_meta(sid))
    out.write("build     " + (", ".join(builds) or "not recorded") + "\n")
    if s.get("signals_partial"):   # honest degradation (contract C4)
        out.write(f"health    partial — {s['signals_partial']}\n")
    if s.get("total_tokens"):
        out.write(f"tokens    {s['total_tokens']}\n")
    if s.get("denied") or s.get("interrupted"):
        denied = s.get("denied", 0) if seen["denied"] else "not observed"
        out.write(f"access    denied {denied}, "
                  f"interrupted {s.get('interrupted', 0)}\n")
    if s.get("agents"):
        parts = ", ".join(f"{k}={v}" for k, v in sorted(s["agents"].items()))
        out.write(f"by agent  {parts}\n")
    if s["tools"]:
        top = sorted(s["tools"].items(), key=lambda kv: -kv[1])
        out.write("by tool   " + ", ".join(f"{k}={v}" for k, v in top[:8]) + "\n")
    events = list(store.iter_events(sid))
    out.write(f"events    {len(events)} recorded; last 5:\n")
    for ev in events[-5:]:
        line = f"  {_fmt_ts(ev.get('ts'))} {ev.get('event', '?'):<12} {ev.get('tool', '')}"
        if ev.get("error"):
            line += "  [ERROR]"
        out.write(line + "\n")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else "help"
    out = sys.stdout

    if cmd == "hook" and len(argv) >= 2:
        return hook.handle(argv[1])
    if cmd == "setup":
        return setup_cmd.run("--write" in argv, out)
    if cmd == "ingest":
        from . import ingest
        out.write(f"ingested/updated {ingest.sweep()} session(s)\n")
        return 0
    if cmd in ("list", "show", "check"):
        try:                       # lazy sweep (contract C8) — never blocks reads
            from . import ingest
            ingest.sweep()
        except Exception:  # noqa: BLE001
            pass
    if cmd == "list":
        return cmd_list(out, argv[1:])
    if cmd == "show" and len(argv) >= 2:
        return cmd_show(argv[1], out)
    if cmd == "check":
        return gate.cmd_check(gate.load_cfg(), out)
    if cmd == "scan":
        return scan.cmd_scan(argv[1:], out)
    if cmd == "depaudit":
        from . import depaudit
        return depaudit.cmd_depaudit(argv[1:], out)
    if cmd == "bulletin" and argv[1:] == ["refresh"]:
        from . import bulletin
        return bulletin.refresh(out)
    if cmd == "rules":
        from . import rules
        return rules.cmd_rules(argv[1:], out)
    if cmd == "witness":
        from . import witness
        return witness.cmd_witness(argv[1:], out)
    if cmd == "journal":            # no lazy sweep: verify must not write
        from . import journal
        return journal.cmd_journal(argv[1:], out)
    if cmd == "recap":
        from . import recap
        return recap.cmd_recap(argv[1:], out)
    if cmd == "patrol":
        from . import patrol
        return patrol.run("--write" in argv, out)
    if cmd in ("--version", "version"):
        out.write(f"llmsnitch {__version__} (build {llmsnitch.build_id()})\n")
        return 0
    out.write(__doc__)
    return 0 if cmd in ("help", "-h", "--help") else 2


if __name__ == "__main__":
    sys.exit(main())
