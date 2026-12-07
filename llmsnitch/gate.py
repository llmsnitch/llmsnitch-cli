"""Fail-rate / health gate over recorded sessions.

Exit codes (NOT inverted like some upstreams):
  0 = pass, 1 = breach, 2 = operational error (nothing to check / bad config).

Health is a transparent heuristic, not a black box:
  health = max(0, round(100 - 3 * fail_rate))
where fail_rate = errors / tool_calls * 100. A session with no tool calls
scores 100 (nothing failed).
"""

import configparser
import json
import math
import os
import re
import time
from datetime import datetime
from pathlib import Path

import llmsnitch

from . import store

EXIT_PASS, EXIT_BREACH, EXIT_OPERATIONAL = 0, 1, 2

DEFAULTS = {
    "max_tool_fail_rate": 15.0,  # percent
    "health_floor": 70,          # 0-100
    "range": "latest",           # latest | today | all
}

CONFIG_PATH = "~/.config/llmsnitch/config"
_CASTERS = {"max_tool_fail_rate": float, "health_floor": int}


def load_cfg():
    """[gate] section with per-key fallback: one malformed value never
    resets its siblings."""
    cfg = dict(DEFAULTS)
    path = os.path.expanduser(CONFIG_PATH)
    if not os.path.exists(path):
        return cfg
    cp = configparser.ConfigParser(inline_comment_prefixes=("#",))
    try:
        cp.read(path)
    except configparser.Error:
        return cfg
    if cp.has_section("gate"):
        s = cp["gate"]
        for key in DEFAULTS:
            raw = s.get(key)
            if raw is None or not raw.strip():
                continue
            caster = _CASTERS.get(key)
            try:
                cfg[key] = caster(raw) if caster else raw.strip()
            except (ValueError, TypeError):
                pass
    return cfg


def health(tool_calls, errors):
    rate = errors * 100.0 / tool_calls if tool_calls else 0.0
    return max(0, round(100 - 3 * rate))


def hook_coverage(settings_path=None):
    """Events from setup_cmd._EVENTS that have no 'llmsnitch hook' command wired.

    Returns [] when the file is missing/unreadable/invalid JSON, or when no
    llmsnitch hook is wired at all (installed elsewhere — stay silent).
    """
    from . import setup_cmd
    sp = Path(settings_path or "~/.claude/settings.json").expanduser()
    try:
        data = json.loads(sp.read_text())
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        return []

    def _cmds(entries):
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for h in entry.get("hooks", []):
                if isinstance(h, dict):
                    yield h.get("command", "")

    # If no llmsnitch hook is wired anywhere, stay silent (not installed here).
    any_wired = any("llmsnitch hook" in cmd
                    for entries in hooks.values()
                    for cmd in _cmds(entries))
    if not any_wired:
        return []

    return [ev for ev in setup_cmd._EVENTS
            if not any("llmsnitch hook" in cmd for cmd in _cmds(hooks.get(ev, [])))]


def _in_range(summaries, rng):
    if rng == "all":
        return summaries
    if rng == "today":
        midnight = datetime.now().replace(hour=0, minute=0, second=0,
                                          microsecond=0).timestamp()
        return [s for s in summaries if (s["started_at"] or 0) >= midnight]
    return summaries[:1]   # latest


def evaluate(cfg, summaries):
    """(verdict, findings). Pure — no I/O, fully testable."""
    findings = []
    for s in summaries:
        reasons = []
        rate = round(s["errors"] * 100.0 / s["tool_calls"], 1) if s["tool_calls"] else 0.0
        h = health(s["tool_calls"], s["errors"])
        if rate > cfg["max_tool_fail_rate"]:
            reasons.append(f"tool-fail {rate}% > {cfg['max_tool_fail_rate']}%")
        if h < cfg["health_floor"]:
            reasons.append(f"health {h} < {cfg['health_floor']}")
        if reasons:
            findings.append({"session_id": s["session_id"], "reasons": reasons,
                             "tool_calls": s["tool_calls"], "errors": s["errors"],
                             "health": h})
    return ("breach" if findings else "pass"), findings


def cmd_check(cfg, out, settings_path=None):
    ids = [sid for sid, _ in store.list_sessions()]
    if not ids:
        out.write("[ERROR] no recorded sessions — run `llmsnitch setup` first\n")
        return EXIT_OPERATIONAL
    summaries = [store.summarize(sid) for sid in ids]
    summaries = _in_range(summaries, cfg["range"])
    if not summaries:
        out.write(f"[ERROR] no sessions in range={cfg['range']}\n")
        return EXIT_OPERATIONAL

    missing = hook_coverage(settings_path)
    if missing:
        out.write(f"hooks: llmsnitch not wired for {', '.join(missing)} — "
                  f"tool failures and denials go unrecorded; "
                  f"re-run `llmsnitch setup --write` from a plain terminal\n")

    calls = sum(s["tool_calls"] for s in summaries)
    out.write(f"checked {len(summaries)} session(s), {calls} tool call(s), "
              f"build {llmsnitch.build_id()}\n")
    if calls == 0:
        out.write("partial — no tool calls judged\n")
    observed = store.observed_counters()
    for h in sorted({s["harness"] for s in summaries}):
        if not observed[h]["errors"]:
            out.write(f"partial — errors not observed for {h}\n")
    first_row = min((s["started_at"] for s in summaries
                     if s["harness"] == "claude-code"
                     and isinstance(s["started_at"], (int, float))), default=None)
    for line in store.partial_lines(store.capture_starts(), ("failures",), first_row):
        out.write(line + "\n")
    verdict, findings = evaluate(cfg, summaries)
    # Honest disablement (contract C4): a health verdict computed over a
    # knowingly-incomplete error signal must say so, pass or breach.
    for note in sorted({s["signals_partial"] for s in summaries
                        if s.get("signals_partial")}):
        out.write(f"health: partial — {note}\n")
    if verdict == "pass":
        out.write(f"[OK] {len(summaries)} session(s) under thresholds "
                  f"(range={cfg['range']})\n")
        return EXIT_PASS
    for f in findings:
        out.write(_finding_line(f) + "\n")
    return EXIT_BREACH


def _finding_line(f):
    return (f"[CRITICAL] session {f['session_id'][:12]}: "
            f"{', '.join(f['reasons'])} "
            f"(tools {f['tool_calls']}, errors {f['errors']}, "
            f"health {f['health']})")


# -- the Patrol's check pass (plan 020) ----------------------------------------

STATE_FILE = "check-state.json"
SEED_WINDOW = 24 * 3600   # first run: one Patrol interval, no backfill


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _load_state():
    """(since, routed): since is None on a first run or unreadable state."""
    try:
        raw = json.loads((store.base_dir() / STATE_FILE).read_text())
    except Exception:   # noqa: BLE001 — missing, corrupt: first run
        return None, {}
    if not isinstance(raw, dict):
        return None, {}
    r = raw.get("routed")
    routed = {k: v for k, v in r.items() if isinstance(k, str)} \
        if isinstance(r, dict) else {}
    since = raw.get("since")   # NaN, ±inf, negative: as good as missing
    ok = _num(since) and math.isfinite(since) and since >= 0
    return (since if ok else None), routed


def _plain(v):
    """Session meta is the watched harness's: no control characters in a banner."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", str(v))


def _save_state(since, routed):
    p = store.base_dir() / STATE_FILE
    store._mkdir_private(p.parent)
    tmp = p.with_name(p.name + ".tmp")
    fd = store._open_private(tmp, os.O_WRONLY | os.O_TRUNC)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps({"since": since, "routed": routed},
                            indent=1, sort_keys=True))
    store._chmod_private(tmp)
    os.replace(str(tmp), str(p))
    store._chmod_private(p)


def patrol(out):
    """The Patrol's fifth pass: judge sessions that ended since the previous
    Patrol against the `check` thresholds and route each breaching session
    once through notify (category check_breach, surface session-check).
    0 pass / 1 breach / 2 operational; never raises."""
    try:
        return _patrol(out)
    except Exception as e:   # noqa: BLE001 — one broken pass never stops the rest
        out.write(f"[ERROR] check: patrol failed ({type(e).__name__})\n")
        return EXIT_OPERATIONAL


def _patrol(out):
    started = time.time()
    since, routed = _load_state()
    if since is None or since > started:
        since = started - SEED_WINDOW
    try:
        ids = [sid for sid, _ in store.list_sessions()]
    except FileNotFoundError:   # no session recorded yet: an idle day
        ids = []
    window = []
    for s in map(store.summarize, ids):
        if _num(s["ended_at"]) and s["ended_at"] >= since:
            window.append(s)
    calls = sum(s["tool_calls"] for s in window)
    out.write(f"check: {len(window)} session(s) ended since "
              f"{datetime.fromtimestamp(since):%Y-%m-%d %H:%M}, "
              f"{calls} tool call(s)\n")
    if calls == 0:
        out.write("partial — no tool calls judged\n")
    findings = evaluate(load_cfg(), window)[1]
    for f in findings:
        out.write(_finding_line(f) + "\n")
    if not findings:
        out.write(f"[OK] {len(window)} session(s) under thresholds\n")
    code = EXIT_BREACH if findings else EXIT_PASS
    try:
        from fs_coil import notify as fs_notify
    except Exception:   # noqa: BLE001 — unsaved state: next Patrol judges again
        return code
    by_sid = {s["session_id"]: s for s in window}
    for f in findings:
        sid = f["session_id"]
        if sid in routed:
            continue
        s = by_sid[sid]
        harness = _plain(s["harness"] if isinstance(s["harness"], str)
                         else "claude-code")
        subject = (f"{sid[:8]} {', '.join(f['reasons'])} "
                   f"(tools {f['tool_calls']}, errors {f['errors']}) "
                   f"{_plain(s['cwd'])}")
        fs_notify.notify("session-check", "check_breach", subject,
                         actor_bucket=f"{harness}:{sid[:8]}")
        routed[sid] = started
    _save_state(started, routed)
    return code
