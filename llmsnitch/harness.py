"""Harness registry + ledger parsers (contract: docs/harness-adapter-contract.md).

An adapter is a declarative entry plus an optional parser (code hook).
Parsers read usage/lifecycle fields and tool calls from a harness's own
session files. Message bodies are skipped unread. A tool call's input is
stored only through hook.clean_input; tool output text is never stored — an
output is read only for the exit marker in its header (contract C6). Facts
come from .dossiers/<name>.md; do not invent fields the dossier doesn't cite.
"""

import hashlib
import json
import re
from datetime import datetime, timezone

from .hook import _clean, clean_input

# Token fields tracked from codex's CUMULATIVE total_token_usage (dossier
# trap 1, verifier-corrected: codex restates token_count rows, so summing
# last_token_usage double-counts — 15/84 real sessions wrong, up to +73%.
# Cumulative deltas are oracle-exact 84/84 against state_5.sqlite and
# attribute spend to the model current at each row).
_CODEX_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens",
                       "reasoning_output_tokens", "total_tokens")


def _zeros():
    return dict.fromkeys(_CODEX_TOKEN_FIELDS, 0)


def _iso_epoch(s):
    if not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _codex_error(pt, p):
    """Dossier §3: only three markers exist, and the signal is partial."""
    if pt == "patch_apply_end":
        return p.get("success") is False
    if pt == "mcp_tool_call_end":
        r = p.get("result")
        if isinstance(r, dict):
            ok = r.get("Ok")
            return "Err" in r or (isinstance(ok, dict) and bool(ok.get("isError")))
    if pt == "exec_command_end":                # pre-0.140 files only
        return p.get("status") == "failed"
    return False


# A cmd string literal inside a codex `exec` JavaScript cell. Every branch
# consumes one character per step: linear per `cmd` occurrence (plan 001).
_CMD_LIT = re.compile(
    r"""(?<![\w$])["']?cmd["']?\s*:\s*"""
    r"""(?:"((?:[^"\\\n]|\\.)*)"|'((?:[^'\\\n]|\\.)*)'|`((?:[^`\\]|\\.)*)`)""",
    re.S)
_UNESC = re.compile(r"\\(.)", re.S)
# Output headers are the only part of an output that is ever read.
_HEAD_SCAN = 4096
# At most 10 digits (a Windows NTSTATUS fits): a longer "code" is output text, not a status.
_EXIT_RE = re.compile(r"^(?:Process exited with code|Exit code:?) (-?\d{1,10})\s*$", re.M)
_SCRIPT_RE = re.compile(r"^Script (completed|failed)\s*$", re.M)


def _cell_commands(src):
    cmds = []
    for m in _CMD_LIT.finditer(src):
        dq, sq, bt = m.groups()
        if dq is not None:
            try:
                cmds.append(json.loads('"' + dq + '"'))
                continue
            except ValueError:
                lit = dq
        else:
            lit = sq if sq is not None else bt
        cmds.append(_UNESC.sub(r"\1", lit))
    return cmds


def _codex_call(pt, p):
    """(tool, native_tool or None, input) for one call row, per the plan 022
    mapping table."""
    name = _clean(p["name"])[:100]
    if pt == "function_call":
        raw = p.get("arguments")
        args = None
        if isinstance(raw, str):
            try:
                args = json.loads(raw)
            except (ValueError, RecursionError):
                pass
        if not isinstance(args, dict):
            return name, None, {"arguments": raw}
        if name == "exec_command" and isinstance(args.get("cmd"), str):
            inp = {k: v for k, v in args.items() if k != "cmd"}
            inp["command"] = args["cmd"]            # cmd wins over a decoy command
            return "Bash", name, inp
        return name, None, args
    src = p.get("input")
    if name == "exec" and isinstance(src, str):
        cmds = _cell_commands(src)
        if cmds:
            return "Bash", name, {"command": "\n".join(cmds)}
        return name, None, {"code": src}
    return name, None, {"input": src}


def _outcome(output):
    """(failed, exit_code or None) from the output's header marker, or None.
    The body after the first "\nOutput:" is never read."""
    if isinstance(output, list):
        output = "\n".join(e["text"] for e in output
                           if isinstance(e, dict) and isinstance(e.get("text"), str))
    if not isinstance(output, str):
        return None
    text = output[:_HEAD_SCAN]
    end = text.find("\nOutput:")
    if end < 0:
        return None
    head = text[:end]
    m = _EXIT_RE.search(head)
    if m:
        code = int(m.group(1))
        return code != 0, code
    m = _SCRIPT_RE.search(head)
    if m:
        return m.group(1) == "failed", None
    return None


def parse_codex(path):
    """One rollout file -> normalized session dict, or None if empty/alien."""
    native_id = cwd = provider = None
    model = None
    models = {}
    prev = {}                                   # last-seen cumulative per field
    events = []
    errors = 0
    calls = {}                                  # call_id -> (tool, tool_use_id)
    first = last = None
    with open(path, errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue                        # fail-soft: truncated tail etc.
            if not isinstance(row, dict):
                continue
            ts = _iso_epoch(row.get("timestamp"))
            if ts is not None:
                first = ts if first is None else min(first, ts)
                last = ts if last is None else max(last, ts)
            p = row.get("payload")
            if not isinstance(p, dict):
                continue
            t, pt = row.get("type"), p.get("type")
            if t == "session_meta" and native_id is None:
                # trap 3: the first session_meta is this session; later ones
                # can carry the parent's id.
                native_id = p.get("id")
                cwd = p.get("cwd")
                provider = p.get("model_provider")
            elif t == "turn_context":
                if p.get("model"):
                    model = _clean(str(p["model"]))[:200]   # harness-controlled string
                    # verifier defect 2b: a declared model must survive even
                    # with no attributed spend (e.g. a superseded azureml://
                    # turn — trap 7's detection signal).
                    models.setdefault(model, _zeros())
                cwd = cwd or p.get("cwd")
            elif pt == "token_count":
                info = p.get("info")
                tot = info.get("total_token_usage") if isinstance(info, dict) else None
                if isinstance(tot, dict):
                    m = models.setdefault(str(model or "unknown"), _zeros())
                    for k in _CODEX_TOKEN_FIELDS:
                        v = tot.get(k)
                        if not isinstance(v, (int, float)):
                            continue
                        d = v - prev.get(k, 0)
                        prev[k] = v
                        if d > 0:               # restated row -> zero delta
                            m[k] += d
            elif t == "response_item" and pt in ("function_call", "custom_tool_call"):
                cid = p.get("call_id")
                if ts is None or not isinstance(cid, str) or not isinstance(p.get("name"), str):
                    continue
                tool, native, inp = _codex_call(pt, p)
                tuid = _clean(cid)[:100]
                inp, cuts = clean_input(inp)
                ev = {"ts": ts, "event": "PreToolUse", "tool": tool,
                      "tool_use_id": tuid, "input": inp}
                if cuts:
                    ev["cut"] = {("input." + k if k else "input"): n
                                 for k, n in cuts.items()}
                if native:
                    ev["native_tool"] = native
                events.append(ev)
                calls[cid] = (tool, tuid)
            elif t == "response_item" and pt in ("function_call_output",
                                                 "custom_tool_call_output"):
                ocid = p.get("call_id")
                call = calls.get(ocid) if isinstance(ocid, str) else None
                res = _outcome(p.get("output")) if call and ts is not None else None
                if res:
                    failed, code = res
                    ev = {"ts": ts, "tool": call[0], "tool_use_id": call[1],
                          "event": "PostToolUseFailure" if failed else "PostToolUse",
                          "error": failed}
                    if code is not None:
                        ev["exit_code"] = code
                    events.append(ev)
                    errors += failed
            elif _codex_error(pt, p):
                errors += 1
                events.append({"ts": ts, "event": "harness_error", "kind": str(pt)})
            # trap 13: turn_aborted/interrupted is NOT an error.
            # trap 12: messages and everything else are skipped unread; tool
            # output is read only for its header's exit marker.
    if native_id is None and not models:
        return None
    return {"native_id": native_id, "cwd": cwd, "provider": provider,
            "models": models, "events": events, "error_count": errors,
            "started_at": first, "ended_at": last,
            "signals_partial": None if calls else (
                "no tool calls found in this codex Ledger file; "
                "tool errors not derived")}


def src_info(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return {"path": _clean(str(path)), "sha256": h.hexdigest()}


# Only fields ingest.sweep reads: session_paths, home_env, home_default,
# parser, version. Everything else a harness dossier records (signing ids, config
# paths, tiers) lives in .dossiers/<name>.md — facts, not code. claude-code
# has no entry: its live capture ships via hooks, and a ledger parser for
# its transcripts is a future team run (contract C2 diff-check).
HARNESSES = {
    # .dossiers/codex.md §8
    "codex": {
        "session_paths": ["~/.codex/sessions/*/*/*/rollout-*.jsonl"],
        "home_env": "CODEX_HOME",               # trap 9: relocates ~/.codex
        "home_default": "~/.codex",
        "parser": parse_codex,
        # Raise when parse_codex's output changes: the next sweep re-ingests
        # every file of this harness (contract C8).
        "version": 3,
    },
}
