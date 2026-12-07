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

import llmsnitch

from . import gate, store

# Upload shapes (plan 023). One shell command that sends a local file to a
# remote: curl -T/--upload-file, -F/--form field=@ or field=<, -d/--data/
# --data-binary/--data-ascii/--data-urlencode @; wget --post-file; nc/ncat/
# netcat/socat reading `<`; scp/rsync with a source operand and a later
# host: target. Sources: ATT&CK T1700 analytic AN2079; Sigma
# proc_creation_lnx_susp_curl_fileupload and lnx_auditd_data_exfil_wget.
# Text only: variables, scripts, `cd` + relative paths, quoting and a cut
# input string all evade it, so a miss proves nothing.
_SPAN = r"(?:[^\n;&|]|\\\n){0,400}?"  # inside one command; `\`-newline continues it
_TOK = r"[^\s'\";&|]"                   # one char of an unquoted word
_HOME = r"(?:~|\$HOME\"?|\$\{HOME\}\"?|/Users/[^/\s'\";&|]+)/"
_PROTECTED = (  # everything under ~/.ssh except a word ending .pub (public key)
    r"(?:" + _HOME + r"\.ssh(?![\w.-])" + _TOK + r"*(?<!\.pub)(?!" + _TOK + r")"
    r"|" + _HOME + r"(?:\.aws|\.gnupg|\.config/gh)(?![\w.-])" + _TOK + r"*"
    r"|" + _HOME + r"(?:\.netrc|\.docker/config\.json|\.kube/config)(?![\w.-])"
    r"|(?:" + _TOK + r"*/)?\.env(?:\.(?!example|sample|template)[\w-]+)?(?![\w./-])"
    r"|" + _TOK + r"*\.pem(?![\w.-])"
    r"|(?:" + _TOK + r"*/)?id_(?:rsa|dsa|ecdsa|ed25519)[\w-]*(?![\w.-]))"
)
_PRE = (  # up to four wrappers before the tool: sudo, env VAR=1, VAR=1, command, ...
    r"(?:(?:sudo|env|command|time|nohup|[A-Za-z_]\w*=[^\s;&|()]*)\s+){0,4}"
)
_ANY_FILE = r"(?!/dev/)[\w.~/$]"                       # not stdin (-), not /dev/*
_ANY_SOURCE = r"[\w.~/$][^\s:'\";&|]*(?=\s)"           # a local word, no host: part
_SENDS = (  # ends where the sent file's operand begins
    r"(?:^|[;&|()\n])\s*" + _PRE + r"(?:"
    r"curl\b" + _SPAN + r"\s(?:-[a-zA-Z]*T\s*|--upload-file\s+"
    r"|(?:-[a-zA-Z]*F\s*|--form\s+)['\"]?[\w.\[\]-]*=[@<]"
    r"|(?:-[a-zA-Z]*d\s*|--data(?:-binary|-ascii|-urlencode)?\s+)['\"]?@)"
    r"|wget\b" + _SPAN + r"\s--post-file(?:=|\s+)"
    r"|(?:nc|ncat|netcat|socat)\b" + _SPAN + r"(?<!<)<(?![<(&])\s*"
    r")['\"]?"
)
# scp/rsync: the source word, not the argument of -i/-F/-o/-e/... (an identity
# file or ssh config is used, not sent), followed later by a host: target.
_TO_HOST = _SPAN + r"\s['\"]?(?:[\w.-]+@)?[\w.-]+:"
_OPT_ARGS = (  # words that follow an option and are read, not sent
    r"(?<!-[cDFfiJloPSe]\s)(?<!--exclude\s)(?<!--include\s)(?<!--exclude-from\s)"
    r"(?<!--include-from\s)(?<!--files-from\s)(?<!--filter\s)(?<!IdentityFile\s)"
)
_COPIES = (r"(?:^|[;&|()\n])\s*" + _PRE + r"(?:scp|rsync)\b(?=" + _TO_HOST + r")"  # host: first, cheaply
           + _SPAN + r"\s" + _OPT_ARGS + r"['\"]?(?!-|\w+File=)")
# Both upload patterns start at one of these words, so a command without one
# cannot match: a C-speed check spares the full pattern on most commands.
_SENDERS = r"\b(?:curl|wget|nc|ncat|netcat|socat|scp|rsync)\b"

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
    {
        "id": "upload-secret-file",
        "severity": "high",
        "tool": "Bash",
        "pattern": _SENDS + _PROTECTED + "|" + _COPIES + _PROTECTED + _TO_HOST,
        "needs": _SENDERS,
        "why": ("sends a key or credential file to a remote; command text only"
                " (ATT&CK T1700 AN2079, Sigma proc_creation_lnx_susp_curl_fileupload)"),
    },
    {
        "id": "upload-file",
        "severity": "low",
        "tool": "Bash",
        "pattern": _SENDS + _ANY_FILE + "|" + _COPIES + _ANY_SOURCE + _TO_HOST,
        "needs": _SENDERS,
        "why": ("sends a local file to a remote; command text only (Sigma"
                " proc_creation_lnx_susp_curl_fileupload says medium; low here)"),
    },
]

_DEFAULT_WINDOW = 7 * 86400  # seconds


def load_rules(path=None):
    """Return compiled rule list. Nonexistent/malformed config → defaults."""
    if path is None:
        path = os.path.expanduser(gate.CONFIG_PATH)

    compiled = []
    for r in DEFAULT_RULES:
        try:
            rx = re.compile(r["pattern"])
            pre = re.compile(r["needs"]) if "needs" in r else None
        except re.error:
            continue
        compiled.append(dict(r, rx=rx, pre=pre))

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


_OUTCOME = {"PostToolUse": "ran", "PostToolUseFailure": "failed", "PermissionDenied": "denied"}


def outcomes(events):
    """tool_use_id -> (ran|failed|denied, agent_type) from the outcome rows."""
    out = {}
    for ev in events:
        oc = _OUTCOME.get(ev.get("event", ""))
        if oc and ev.get("tool_use_id"):
            out[ev["tool_use_id"]] = (oc, ev.get("agent_type"))
    return out


def check_events(rules, events):
    """Return breach dicts in event order."""
    outcome_of = outcomes(events)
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
            pre = rule.get("pre")
            if pre is not None and not pre.search(text):
                continue
            if not rule["rx"].search(text):
                continue
            if tid and tid in outcome_of:
                outcome, out_atype = outcome_of[tid]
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


def _write_bounds(out, n_sessions, n_calls, first_row, n_cut):
    out.write(f"audited {n_sessions} session(s), {n_calls} tool call(s), "
              f"build {llmsnitch.build_id()}\n")
    for line in store.partial_lines(store.capture_starts(),
                                    ("call ids", "failures", "denials",
                                     "whole strings"), first_row):
        out.write(line + "\n")
    if n_cut:
        out.write(f"partial — {n_cut} call input(s) cut; "
                  "text past the stored part was not checked\n")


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
            window_secs = store.parse_since(argv[i] if i < len(argv) else None)
            if window_secs is None:
                out.write("[ERROR] --since: expected NNh or NNd\n")
                return 2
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
    n_sessions = n_calls = n_cut = 0
    first_row = None   # earliest hook-recorded row in the window

    for sid, _mtime in sessions:
        meta = store.read_meta(sid)
        evs = list(store.iter_events(sid))
        hooked = meta.get("harness", "claude-code") == "claude-code"
        calls = 0
        for e in evs:
            ts = e.get("ts")
            if not isinstance(ts, (int, float)) or ts < cutoff:
                continue
            if e.get("event") == "PreToolUse":
                calls += 1
                n_cut += bool(e.get("cut"))
            if hooked and (first_row is None or ts < first_row):
                first_row = ts
        n_calls += calls
        n_sessions += 1 if calls else 0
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
        _write_bounds(out, n_sessions, n_calls, first_row, n_cut)
        return 0

    parts = [f"{v} {k}" for k, v in sev_counts.items() if v]
    out.write(f"{n_breach_sessions} session(s) with breaches: {', '.join(parts)}\n")
    _write_bounds(out, n_sessions, n_calls, first_row, n_cut)
    return 1 if actionable else 0


# ── notify routing ────────────────────────────────────────────────────────────

STATE_FILE = "rules-state.json"


def _state_path():
    return store.base_dir() / STATE_FILE


def _load_state():
    """routed {key: ts_notified}."""
    try:
        raw = json.loads(_state_path().read_text())
    except Exception:   # noqa: BLE001 — missing, corrupt: start empty
        return {}
    if not isinstance(raw, dict):
        return {}
    r = raw.get("routed")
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


def _breach_key(rule_id, sid, ts):
    return f"rule_breach|{rule_id}|{sid[:8]}|{int(ts)}"


def route(breaches, sid):
    """Route actionable breaches for one session to notify. Never raises."""
    try:
        from fs_coil import notify as fs_notify
    except Exception:   # noqa: BLE001
        return False
    try:
        routed = _load_state()
        before = json.dumps(routed, sort_keys=True)
        sid8 = sid[:8]
        for b in breaches or []:
            if b.get("severity") not in ("medium", "high"):
                continue
            if b.get("outcome") not in ("ran", "unknown"):
                continue
            key = _breach_key(b["rule"], sid, b["ts"])
            if key in routed:
                continue
            ts_str = datetime.fromtimestamp(b["ts"]).strftime("%Y-%m-%d %H:%M")
            cwd = b.get("cwd", "")
            subject = (f"[{b['severity'].upper()}] {b['rule']} {b['outcome']}"
                       f" {sid8} {ts_str} {cwd}")
            fs_notify.notify("hook-rules", "rule_breach", subject,
                             actor_bucket=f"claude-code:{sid8}",
                             record_only=False)
            routed[key] = time.time()
        if json.dumps(routed, sort_keys=True) != before:
            _save_state(routed)
        return True
    except Exception:   # noqa: BLE001
        return False


def patrol(out):
    """7d window, render + route. Returns 0/1/2. Never raises."""
    try:
        loaded = load_rules()
        sessions = store.list_sessions()
        now = time.time()
        cutoff = now - _DEFAULT_WINDOW
        n_breach_sessions = 0
        sev_counts = {}
        actionable = False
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
                out.write(
                    f"[{b['severity'].upper()}] {b['rule']} {b['outcome']}"
                    f" {ts_str} {b['excerpt']}\n"
                )
                sev_counts[b["severity"]] = sev_counts.get(b["severity"], 0) + 1
                if b["severity"] in ("medium", "high") and b["outcome"] in ("ran", "unknown"):
                    actionable = True
            route([dict(b, cwd=cwd) for b in windowed], sid)
        if n_breach_sessions == 0:
            out.write("[OK] no rule breaches in window\n")
            return 0
        parts = [f"{v} {k}" for k, v in sev_counts.items() if v]
        out.write(f"{n_breach_sessions} session(s) with breaches: {', '.join(parts)}\n")
        return 1 if actionable else 0
    except Exception as e:   # noqa: BLE001
        try:
            out.write(f"[ERROR] rules: patrol failed ({type(e).__name__})\n")
        except Exception:   # noqa: BLE001
            pass
        return 2
