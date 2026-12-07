"""House-rules audit surface: checks recorded tool calls against a rule pack.

Usage: llmsnitch rules [--since N(h|d)] [--list]
Exit: 1 if any medium/high breach ran or has unknown outcome; 0 otherwise; 2 bad args.
"""

import configparser
import json
import os
import re
import time
from datetime import datetime

from . import gate, store

DEFAULT_RULES = [
    {
        "id": "no-verify",
        "severity": "high",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*git\s+(?:commit|push)\b[^\n]{0,300}\s--no-verify\b",
        "why": "skips pre-commit hooks that enforce project rules",
    },
    {
        "id": "force-push",
        "severity": "high",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*git\s+push\b[^\n;&|]{0,300}\s(?:--force|-f)(?![\w-])",
        "why": "overwrites remote history and bypasses branch protection",
    },
    {
        "id": "reset-hard",
        "severity": "medium",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*git\s+reset\b[^\n;&|]{0,300}\s--hard\b",
        "why": "discards uncommitted work irreversibly",
    },
    {
        "id": "rm-rf",
        "severity": "medium",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*rm\b(?=[^\n;&|]{0,400}\s--?[a-zA-Z]*[rR])(?=[^\n;&|]{0,400}\s--?[a-zA-Z]*[fF])",
        "why": "recursive force-delete with no undo",
    },
    {
        "id": "sudo",
        "severity": "medium",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*sudo\b",
        "why": "escalates to root unexpectedly",
    },
    {
        "id": "curl-pipe-shell",
        "severity": "high",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*(?:curl|wget)\b[^|\n]{0,400}\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b",
        "why": "executes remotely fetched code without inspection",
    },
    {
        "id": "keychain-read",
        "severity": "high",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*security\s+find-(?:generic|internet)-password\b[^\n;&|]{0,300}\s-[a-zA-Z]*[wg]\b",
        "why": "reads credentials directly from macOS Keychain",
    },
    {
        "id": "skip-permissions",
        "severity": "high",
        "tool": "Bash",
        "pattern": r"--dangerously-skip-permissions\b",
        "why": "disables Claude Code permission gates entirely",
    },
    {
        "id": "git-clean-force",
        "severity": "medium",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*git\s+clean\b[^\n;&|]{0,200}\s--?[a-zA-Z]*[fF]",
        "why": "removes untracked files with no undo",
    },
    {
        "id": "chmod-777",
        "severity": "low",
        "tool": "Bash",
        "pattern": r"(?:^|[;&|()\n])\s*chmod\b[^\n]{0,200}\b0?777\b",
        "why": "grants world-writable permissions",
    },
]

_DEFAULT_WINDOW = 7 * 86400  # seconds
_SINCE_RE = re.compile(r"(\d+)([hd])")


def load_rules(path=None):
    """Return compiled rule list. Nonexistent/malformed config → defaults."""
    if path is None:
        path = os.path.expanduser(gate.CONFIG_PATH)

    compiled = []
    for r in DEFAULT_RULES:
        try:
            rx = re.compile(r["pattern"])
        except re.error:
            continue
        compiled.append(dict(r, rx=rx))

    cp = configparser.ConfigParser(interpolation=None)
    try:
        found = cp.read(path)
    except configparser.Error:
        return compiled
    if not found:
        return compiled

    by_id = {r["id"]: r for r in compiled}
    for section in cp.sections():
        if not section.startswith("rule."):
            continue
        rid = section[5:]
        sec = cp[section]
        pat = sec.get("pattern", "").strip()
        if not pat:
            continue
        try:
            rx = re.compile(pat)
        except re.error:
            continue
        by_id[rid] = {
            "id": rid,
            "severity": sec.get("severity", "medium").strip().lower(),
            "tool": sec.get("tool", "Bash").strip(),
            "pattern": pat,
            "why": sec.get("why", "").strip(),
            "rx": rx,
        }

    disabled = set()
    if cp.has_section("rules"):
        raw = cp["rules"].get("disable", "")
        disabled = {x.strip() for x in raw.split(",") if x.strip()}

    return [r for r in by_id.values() if r["id"] not in disabled]


def _input_text(ev):
    """Extract text to match against a rule, based on the event tool."""
    tool = ev.get("tool", "Bash")
    inp = ev.get("input") or {}
    if tool == "Bash":
        return str(inp.get("command", ""))
    if "file_path" in inp:
        return str(inp["file_path"])
    return json.dumps(inp)


def check_events(rules, events):
    """Return breach dicts in event order."""
    # outcome map: tool_use_id → ("ran"|"failed"|"denied", agent_type)
    outcomes = {}
    for ev in events:
        etype = ev.get("event", "")
        tid = ev.get("tool_use_id")
        if not tid:
            continue
        atype = ev.get("agent_type")
        if etype == "PostToolUse":
            outcomes[tid] = ("ran", atype)
        elif etype == "PostToolUseFailure":
            outcomes[tid] = ("failed", atype)
        elif etype == "PermissionDenied":
            outcomes[tid] = ("denied", atype)

    breaches = []
    for ev in events:
        if ev.get("event") != "PreToolUse":
            continue
        tool = ev.get("tool", "Bash")
        ts = ev.get("ts", 0)
        tid = ev.get("tool_use_id")
        pre_atype = ev.get("agent_type")
        text = _input_text(ev)

        for rule in rules:
            if rule.get("tool", "Bash") != tool:
                continue
            if not rule["rx"].search(text):
                continue
            if tid and tid in outcomes:
                outcome, out_atype = outcomes[tid]
                agent_type = out_atype if out_atype is not None else pre_atype
            else:
                outcome, agent_type = "unknown", pre_atype
            breaches.append({
                "rule": rule["id"],
                "severity": rule["severity"],
                "why": rule["why"],
                "ts": ts,
                "tool": tool,
                "excerpt": text.replace("\n", " ")[:200],
                "outcome": outcome,
                "agent_type": agent_type,
            })
    return breaches


def cmd_rules(argv, out, config_path=None):
    """Entry point for `llmsnitch rules`. Returns exit code."""
    window_secs = _DEFAULT_WINDOW
    listing = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--list":
            listing = True
        elif arg == "--since":
            i += 1
            if i >= len(argv):
                out.write("[ERROR] --since requires a value (e.g. 7d, 24h)\n")
                return 2
            m = _SINCE_RE.fullmatch(argv[i])
            if not m:
                out.write(f"[ERROR] invalid --since {argv[i]!r}; use Nh or Nd\n")
                return 2
            n, unit = int(m.group(1)), m.group(2)
            window_secs = n * (3600 if unit == "h" else 86400)
        else:
            out.write(f"[ERROR] unknown argument {arg!r}\n")
            return 2
        i += 1

    loaded = load_rules(config_path)

    if listing:
        for r in loaded:
            out.write(f"{r['id']}  {r['severity']}  {r.get('tool', 'Bash')}  {r['why']}\n")
        return 0

    sessions = store.list_sessions()
    if not sessions:
        out.write("[OK] no sessions recorded\n")
        return 0

    now = time.time()
    cutoff = now - window_secs
    n_breach_sessions = 0
    sev_counts = {"high": 0, "medium": 0, "low": 0}
    actionable = False  # any medium/high breach with ran or unknown outcome

    for sid, _mtime in sessions:
        meta = store.read_meta(sid)
        evs = list(store.iter_events(sid))
        windowed = [b for b in check_events(loaded, evs) if b["ts"] >= cutoff]
        if not windowed:
            continue
        n_breach_sessions += 1
        harness = meta.get("harness", "claude-code")
        started = meta.get("started_at")
        start_str = (datetime.fromtimestamp(started).strftime("%Y-%m-%d %H:%M")
                     if started else "?")
        cwd = meta.get("cwd", "")
        out.write(f"== {sid} ({harness}, {start_str}, {cwd}) ==\n")
        for b in windowed:
            ts_str = datetime.fromtimestamp(b["ts"]).strftime("%Y-%m-%d %H:%M")
            out.write(f"[{b['severity'].upper()}] {b['rule']} {b['outcome']} {ts_str} {b['excerpt']}\n")
            sev_counts[b["severity"]] = sev_counts.get(b["severity"], 0) + 1
            if b["severity"] in ("medium", "high") and b["outcome"] in ("ran", "unknown"):
                actionable = True

    if n_breach_sessions == 0:
        out.write("[OK] no rule breaches in window\n")
        return 0

    parts = [f"{v} {k}" for k, v in sev_counts.items() if v]
    out.write(f"{n_breach_sessions} session(s) with breaches: {', '.join(parts)}\n")
    return 1 if actionable else 0
