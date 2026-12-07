"""Claude Code hook handler — the HOT PATH. Fires on every tool call.

Contract: read the hook payload from stdin, append one NDJSON event, exit 0.
ALWAYS exit 0 and print nothing — a tracing tool must never block or slow the
agent it observes. Any failure here is swallowed by design.

Secrets are redacted BEFORE anything touches disk.
"""

import json
import re
import sys
import unicodedata

import llmsnitch

from . import store, transcript

# Common credential shapes. Redaction happens at capture time — a secret that
# never lands on disk can't leak later. Patterns are chosen for high
# specificity: a false negative (missed secret) is worse than a false
# positive (redacted innocuous string), so shapes with too-generic
# alphabets (e.g. bare 52-char base32, indistinguishable from hex hashes)
# are intentionally not included until a safer heuristic exists.
_SECRET = re.compile(
    r"(sk-[A-Za-z0-9_-]{8,}"                    # OpenAI / Anthropic (sk-, sk-ant-*)
    r"|gh[pousr]_[A-Za-z0-9]{10,}"              # GitHub tokens
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"            # Slack tokens
    r"|AKIA[0-9A-Z]{16}"                        # AWS access key ids
    r"|eyJ[A-Za-z0-9_-]{40,}"                   # JWTs
    r"|Bearer\s+[A-Za-z0-9._~+/=-]{20,}"        # HTTP Authorization: Bearer
    r"|-----BEGIN[ A-Z]*PRIVATE KEY-----"       # PEM/OpenSSH private key headers
    r")"
)

_MAX_STR = 2000   # per-string cap: traces are for auditing, not archiving blobs
# Plan 021 (zero trust): the bound on a call's tool-input strings. Data
# minimisation: the Record keeps the start of a string, never a whole file.
# Rows carry it as "bound"; a row without one predates cut marks.
_MAX_INPUT_STR = 2000
# Redaction window past a cap: wide enough for every pattern's match.
_MARGIN = 512
# Where a window ends inside kept text, a credential can be cut short of what
# a pattern needs (a token's minimum length, a URL's closing "@") and stay
# unmatched. Text this close to the window's end is dropped; it must stay
# under _MARGIN or ordinary strings would lose kept text.
_TAIL = 448

# Credential shapes beyond _SECRET, redacted in the same places. Kept apart
# from _SECRET because scan.py embeds _SECRET to judge config files at rest,
# where a "password=" line is not a finding. Every pattern is linear: no
# nested quantifier, each character is consumed once per match.
_URL_CRED = re.compile(r"([A-Za-z][A-Za-z0-9+.-]{0,15}://)[^\s/:@]+:[^\s/@]+(?=@)")
_ASSIGN = re.compile(
    r"((?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|token)"
    r"""["']?[ \t]{0,3}[:=][ \t]{0,3})"""
    r"""("[^"\n]{4,}"|'[^'\n]{4,}'|[^\s"',;&)]{4,})""",
    re.IGNORECASE)
# US SSN: not area 000, 666 or 9xx; not group 00; not serial 0000.
_SSN = re.compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")


def _scrub(s):
    """_SECRET plus the shapes above: every kept character passes through it."""
    s = _SECRET.sub("<redacted>", s)
    s = _URL_CRED.sub(r"\1<redacted>", s)
    s = _ASSIGN.sub(r"\1<redacted>", s)
    return _SSN.sub("<redacted>", s)


# UTR #36 / UAX #9 invisible + bidi + variation-selector + Tag codepoints.
# Matches Ramparts src/normalize.rs::is_invisible — see
# .research/unicode-evasion-redaction.md for the derivation, benchmarks,
# and the honest-limits list (Cyrillic homoglyphs, base64 wrapping, and
# soft-hyphen splits are documented non-goals).
_INV_RE = re.compile(
    "["
    "\u200b-\u200f"          # ZWSP, ZWNJ, ZWJ, LRM, RLM
    "\u2060-\u2064"          # word joiner, invisible operators
    "\u202a-\u202e"          # LRE/RLE/PDF/LRO/RLO (Trojan Source)
    "\u2066-\u2069"          # LRI/RLI/FSI/PDI
    "\ufeff"                  # BOM / zero-width no-break space
    "\ufe00-\ufe0f"          # variation selectors
    "\U000e0000-\U000e007f"  # Unicode Tags block
    "]"
)


def _canonical(s):
    """Fold Unicode evasion into scannable form: strip invisibles, NFKC.

    Cost tiers, measured on 2 KB strings (this machine, CPython 3):
    pure ASCII exits on one C-level `isascii()` call (~0.07 µs — the
    overwhelmingly common case, and the one the hot-path budget is about);
    benign non-ASCII pays a regex search miss + NFKC (~24 µs — rare in
    agent traffic); strings actually carrying an invisible codepoint, i.e.
    attack-shaped input, pay search + strip + fold (~56 µs). Keep it
    tiered: a per-char Python loop costs ~280 µs and must not come back.
    """
    if s.isascii():
        return s
    if _INV_RE.search(s):
        s = _INV_RE.sub("", s)
    return unicodedata.normalize("NFKC", s)


def _redact(obj, cap):
    """(kept text, text was lost) for one string."""
    # Margin past the cap: redact first, cut second, so a secret straddling
    # the cut is matched before the truncation strands an unmatchable
    # fragment.
    s = obj[:cap + _MARGIN]
    red = None
    canon = _canonical(s)
    if canon != s:
        red_c = _scrub(canon)
        if red_c != canon:
            # A secret only visible after folding (zero-width split,
            # fullwidth homoglyph, bidi override). Store the redacted
            # canonical view — losing the original bytes is the right
            # trade for a secret; benign non-ASCII takes the raw path.
            red = red_c
    if red is None:
        red = _scrub(s)
    truncated = len(obj) > len(s)
    lost = truncated or len(red) > cap
    if truncated:
        # Folding and redaction can leave the window's end inside the kept
        # text; a credential cut off there is a fragment no pattern matches.
        red = red[:max(0, len(red) - _TAIL)]
    return red[:cap], lost


def _walk(obj, cap, path, cuts, depth=0):
    """Redacted copy of obj, every string held to cap. When cuts is a dict,
    each string that lost text is recorded in it under its dotted path."""
    if depth > 6:
        return "<deep>"
    if isinstance(obj, str):
        red, lost = _redact(obj, cap)
        if cuts is not None and lost:
            cuts[".".join(path)] = len(obj)
        return red
    if isinstance(obj, dict):
        out = {}
        for k, v in list(obj.items())[:50]:
            key = _walk(str(k), 100, path, None, depth + 1)
            out[key] = _walk(v, cap, path + (key,), cuts, depth + 1)
        return out
    if isinstance(obj, list):
        return [_walk(v, cap, path + (str(i),), cuts, depth + 1)
                for i, v in enumerate(obj[:50])]
    return obj


def _clean(obj, depth=0):
    return _walk(obj, _MAX_STR, (), None, depth)


def clean_input(obj):
    """(cleaned, cuts) for a call's tool input (plan 021, interface I1).

    cleaned is _clean(obj) with every string held to _MAX_INPUT_STR. cuts maps
    the dotted path of each string that lost text (stored dict key or list
    index per segment, "" for a top-level string) to its original length."""
    cuts = {}
    return _walk(obj, _MAX_INPUT_STR, (), cuts), cuts


def _excerpt(s, cap=400):
    """(kept text, original length if text was lost else None)."""
    red, lost = _redact(s, cap)
    return red, (len(s) if lost else None)


def _is_error(resp):
    """Documented heuristic: an explicit error marker in the tool response."""
    if not isinstance(resp, dict):
        return False
    return bool(resp.get("is_error") or resp.get("isError") or resp.get("error"))


def handle(event_name, stdin=None):
    """Process one hook invocation. Returns 0 unconditionally."""
    try:
        payload = json.load(stdin or sys.stdin)
        if not isinstance(payload, dict):
            return 0
    except Exception:   # noqa: BLE001 — incl. RecursionError on absurdly deep JSON
        return 0

    try:
        sid = str(payload.get("session_id") or "unknown")
        ev = {"ts": store.now(), "event": event_name}
        tool = payload.get("tool_name")
        if tool:
            ev["tool"] = str(tool)[:100]

        agent_id = payload.get("agent_id")
        if agent_id:
            ev["agent_id"] = _clean(str(agent_id))[:100]
            agent_type = payload.get("agent_type")
            if agent_type:
                ev["agent_type"] = _clean(str(agent_type))[:100]

        tuid = payload.get("tool_use_id")
        if tuid:
            ev["tool_use_id"] = _clean(str(tuid))[:100]

        if event_name == "PreToolUse":
            ev["input"], cuts = clean_input(payload.get("tool_input"))
            ev["bound"] = _MAX_INPUT_STR
            if cuts:
                ev["cut"] = {("input." + p if p else "input"): n
                             for p, n in cuts.items()}
        elif event_name == "PostToolUse":
            resp = payload.get("tool_response")
            err = _is_error(resp)
            ev["error"] = err
            if err:  # keep an excerpt only on failure — successes stay lean
                text, n = _excerpt(json.dumps(resp)) if resp else ("", None)
                ev["error_excerpt"] = text
                if n is not None:
                    ev["cut"] = {"error_excerpt": n}
        elif event_name == "PostToolUseFailure":
            interrupted = bool(payload.get("is_interrupt"))
            ev["error"] = not interrupted
            if interrupted:
                ev["interrupted"] = True
            err_str = str(payload.get("error") or "")
            text, n = _excerpt(err_str)
            ev["error_excerpt"] = text
            if n is not None:
                ev["cut"] = {"error_excerpt": n}
        elif event_name == "PermissionDenied":
            text, n = _excerpt(str(payload.get("reason") or ""))
            ev["reason"] = text
            if n is not None:
                ev["cut"] = {"reason": n}
        elif event_name == "SubagentStop":
            tp = payload.get("agent_transcript_path")
            if tp:
                totals = transcript.usage_from_transcript(tp)
                if totals:
                    ev["tokens"] = transcript.total_tokens(totals)
                    ev["models"] = sorted(totals)
                    ev["tokens_by_model"] = totals
            # append-only: concurrent subagents would race a meta.json rewrite
        elif event_name == "Stop":
            _finalize(sid, payload)

        store.append_event(sid, ev)
    except Exception:   # noqa: BLE001 — hot path must never propagate
        pass
    return 0


def _finalize(sid, payload):
    """On Stop: fold transcript usage into meta.json."""
    meta = store.read_meta(sid)
    meta["session_id"] = sid
    if "started_at" not in meta:   # _first_ts reads the whole events file
        meta["started_at"] = _first_ts(sid) or store.now()
    meta["ended_at"] = store.now()
    meta["cwd"] = _clean(str(payload.get("cwd") or ""))
    tp = payload.get("transcript_path")
    if tp:
        totals = transcript.usage_from_transcript(tp)
        if totals:
            meta["total_tokens"] = transcript.total_tokens(totals)
            meta["models"] = sorted(totals)
            meta["tokens_by_model"] = totals
    try:
        store.add_build(meta, llmsnitch.build_id())
    except Exception:   # noqa: BLE001 — a build we cannot compute stays unrecorded
        pass
    store.write_meta(sid, meta)


def _first_ts(sid):
    for ev in store.iter_events(sid):
        return ev.get("ts")
    return None
