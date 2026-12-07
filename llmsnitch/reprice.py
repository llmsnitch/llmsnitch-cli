"""Historical re-pricing: recompute stored session costs from Claude Code transcripts.

Usage: llmsnitch reprice [--since N(h|d)] [--dry-run]
Exit: 0 ok / 2 bad args.
"""

import glob as _glob
import os
import re
import time
from pathlib import Path

from . import store
from . import transcript as _tr


def _projects_root(pr):
    if pr is not None:
        return Path(pr)
    env = os.environ.get("LLMSNITCH_CLAUDE_PROJECTS")
    if env:
        return Path(env)
    return Path("~/.claude/projects").expanduser()


def _unique_prefix(sid, all_sids):
    """Shortest unique prefix of sid in all_sids, minimum 8 chars."""
    min_len = min(8, len(sid))
    for length in range(min_len, len(sid) + 1):
        prefix = sid[:length]
        if sum(1 for s in all_sids if s.startswith(prefix)) == 1:
            return prefix
    return sid


def find_transcripts(sid, meta, projects_root=None):
    """(main_path or None, sorted list of subagent Path objects)."""
    pr = _projects_root(projects_root)
    # main: prefer meta["transcript_path"] when the file exists
    main = None
    tp = meta.get("transcript_path")
    if tp:
        p = Path(tp)
        if p.is_file():
            main = p
    if main is None:
        matches = sorted(Path(pr).glob(f"*/{sid}.jsonl"))
        if matches:
            main = matches[0]
    # subagents: recursive glob under <slug>/<sid>/subagents/
    pattern = str(Path(pr) / "*" / sid / "subagents" / "**" / "agent-*.jsonl")
    subs = sorted(Path(p) for p in _glob.glob(pattern, recursive=True))
    return main, subs


def cmd_reprice(argv, out, projects_root=None):
    """'llmsnitch reprice [--since N(h|d)] [--dry-run]'. Returns exit code."""
    argv = list(argv)
    dry_run = False
    since_secs = 14 * 86400  # default 14d

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--dry-run":
            dry_run = True
            i += 1
        elif arg == "--since" and i + 1 < len(argv):
            val = argv[i + 1]
            m = re.match(r"^(\d+)(h|d)$", val)
            if not m:
                out.write(f"[ERROR] --since: expected NNh or NNd, got {val!r}\n")
                return 2
            n = int(m.group(1))
            since_secs = n * (3600 if m.group(2) == "h" else 86400)
            i += 2
        else:
            out.write(f"[ERROR] unknown reprice option: {arg!r}\n")
            return 2

    cutoff = time.time() - since_secs
    sessions = store.list_sessions()  # [(sid, start_ts)], newest-first
    all_sids = [s for s, _ in sessions]

    repriced = unchanged = no_transcript = 0
    old_total = new_total = 0.0

    for sid, ts in sessions:
        if ts < cutoff:
            continue
        meta = store.read_meta(sid)
        harness = meta.get("harness") or "claude-code"
        if harness != "claude-code":
            continue  # non-claude harness: skip silently

        main, subs = find_transcripts(sid, meta, projects_root)
        if main is None:
            no_transcript += 1
            continue

        totals = _tr.usage_from_transcript(str(main))
        if not totals:
            no_transcript += 1
            continue

        new_cost, new_tokens, unknown = _tr.estimate_cost(totals)
        new_models = sorted(totals)

        # backfill subagents only when no live SubagentStop rows carry cost_usd
        has_live = any(
            ev.get("event") == "SubagentStop" and ev.get("cost_usd") is not None
            for ev in store.iter_events(sid)
        )
        new_sub = None
        new_sub_tok = None
        if not has_live and subs:
            sub_cost = 0.0
            sub_tok = 0
            for sp in subs:
                st = _tr.usage_from_transcript(str(sp))
                if st:
                    c, tk, _ = _tr.estimate_cost(st)
                    sub_cost += c
                    sub_tok += tk
            new_sub = round(sub_cost, 4)
            new_sub_tok = sub_tok

        # idempotency: skip when cost, models, sub, and cost_note are all unchanged
        old_cost = meta.get("cost_usd")
        old_sub = meta.get("subagent_cost_usd")
        expected_note = "unknown model priced at sonnet tier" if unknown else None
        if (old_cost is not None
                and abs(old_cost - new_cost) < 1e-9
                and old_sub == new_sub
                and meta.get("models") == new_models
                and meta.get("cost_note") == expected_note):
            unchanged += 1
            continue

        if not dry_run:
            new_meta = dict(meta)
            new_meta["cost_usd"] = new_cost
            new_meta["total_tokens"] = new_tokens
            new_meta["models"] = new_models
            if unknown:
                new_meta["cost_note"] = expected_note
            else:
                new_meta.pop("cost_note", None)
            if new_sub is not None:
                new_meta["subagent_cost_usd"] = new_sub
                new_meta["subagent_tokens"] = new_sub_tok
            store.write_meta(sid, new_meta)

        repriced += 1
        old_total += old_cost or 0
        new_total += new_cost + (new_sub or 0)

        prefix = _unique_prefix(sid, all_sids)
        old_str = f"~${old_cost:.2f}" if old_cost is not None else "-"
        line = f"{prefix}  {old_str} → ~${new_cost:.2f}"
        if new_sub:
            line += f" (+ ~${new_sub:.2f} subagents)"
        out.write(line + "\n")

    parts = [f"{repriced} repriced"]
    if unchanged:
        parts.append(f"{unchanged} unchanged")
    if no_transcript:
        parts.append(f"{no_transcript} no transcript")
    out.write(f"{', '.join(parts)}; ~${old_total:.2f} → ~${new_total:.2f}\n")
    return 0
