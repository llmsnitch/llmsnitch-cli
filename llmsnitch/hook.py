"""Claude Code hook handler — the HOT PATH. Fires on every tool call.

Contract: read the hook payload from stdin, append one NDJSON event, exit 0.
ALWAYS exit 0 and print nothing — a tracing tool must never block or slow the
agent it observes. Any failure here is swallowed by design.

Secrets are redacted BEFORE anything touches disk.
"""

import bisect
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
#
# Cost is per branch, and a branch that does not start with a literal defeats
# the engine's first-character skip: every branch starts with a literal, there
# is no left boundary, and branches sharing a first character are grouped under
# it. Tails are floors, never caps, so a longer token is redacted to its end.
_SECRET = re.compile(
    r"(s(?:k-[A-Za-z0-9_-]{8,}"                 # OpenAI / Anthropic (sk-, sk-ant-*)
    r"|k_(?:live|test|prod)_[A-Za-z0-9]{16,}"   # Stripe secret key
    r"|b_secret_[A-Za-z0-9_-]{20,}"             # Supabase secret key
    r"|bp_[a-z0-9]{40,}"                        # Supabase personal access token
    r"|ha256~[A-Za-z0-9_-]{43,})"               # OpenShift OAuth token
    r"|g(?:h[pousr]_[A-Za-z0-9]{10,}"           # GitHub tokens
    r"|ithub_pat_[A-Za-z0-9_]{36,}"             # GitHub fine-grained PAT
    r"|l(?:pat|oas|dt|rt|rtr|cbt|ptt|ft|imt|agent|wt|soat|ffct)-[A-Za-z0-9_.-]{20,})"  # GitLab
    r"|x(?:ox(?:[baprs]-[A-Za-z0-9-]{10,}"      # Slack tokens
    r"|e(?:\.(?:xox[bp]|xapp))?-[0-9]-[A-Za-z0-9-]{10,})"  # Slack rotating (xoxe-, xoxe.xoxp-)
    r"|app-[0-9]-[A-Za-z0-9-]{10,})"            # Slack app-level token
    r"|A(?:KIA[0-9A-Z]{16}"                     # AWS access key ids
    r"|(?:SIA|BIA|CCA)[0-9A-Z]{16}(?![0-9A-Z])"  # AWS temporary / bearer-token key ids
    r"|BSK[A-Za-z0-9+/]{109,}={0,2}"            # Amazon Bedrock long-lived key
    r"|TATT3[A-Za-z0-9_=-]{100,}"               # Atlassian API token
    r"|ccountKey=[A-Za-z0-9+/]{40,}={0,2})"     # Azure Storage / Cosmos DB account key
    r"|rk_(?:live|test|prod)_[A-Za-z0-9]{16,}"  # Stripe restricted key
    r"|npm_[A-Za-z0-9]{36,}"                    # npm access token
    r"|p(?:ypi-AgE[A-Za-z0-9_-]{50,}"           # PyPI upload token
    r"|plx-[A-Za-z0-9]{48,}"                    # Perplexity
    r"|scale_(?:tkn|oauth|pw)_[A-Za-z0-9=._-]{32,})"  # PlanetScale
    r"|h(?:f_[A-Za-z0-9]{30,}"                  # Hugging Face
    r"|v[sbr]\.[A-Za-z0-9_-]{24,}"              # HashiCorp Vault
    r"|ooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9+/]{20,})"  # Slack webhook
    r"|api_org_[A-Za-z0-9]{30,}"                # Hugging Face org token
    r"|whsec_[A-Za-z0-9+/=]{24,}"               # Stripe webhook secret
    r"|d(?:api[a-f0-9]{32,}"                    # Databricks
    r"|o[por]_v1_[a-f0-9]{64,}"                 # DigitalOcean
    r"|ckr_[po]at_[A-Za-z0-9_-]{20,})"          # Docker Hub PAT / OAT
    r"|lin_api_[A-Za-z0-9]{40,}"                # Linear
    r"|SG\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{39,}"  # SendGrid
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{8,}"
    r"(?:\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+)?)?"  # JWS (3) / JWE (5); {} claims = e30
    r"|eyJ[A-Za-z0-9_-]{8,}\.\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"  # JWE alg dir
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"       # JWT cut inside its payload
    r"|eyJ[A-Za-z0-9_-]{40,}"                         # JWT cut inside its header
    r"|Bearer\s+[A-Za-z0-9._~+/=-]{20,}"        # HTTP Authorization: Bearer
    r"|-----BEGIN[ A-Z]*PRIVATE KEY(?: BLOCK)?-----"  # PEM/OpenSSH/PGP private key headers
    r")"
)

# Per-string cap (plan 021, zero trust): the Record keeps the start of a
# string, never a whole file. PreToolUse rows carry it as "bound"; a row
# without one predates cut marks.
_MAX_STR = 2000
# Redaction window: the raw first cap characters plus this raw margin, so a
# secret straddling the cut is matched in full before the truncation. The
# window is raw, not folded: it costs O(window) however a string is padded.
# Its end snaps forward to whitespace (at most _SNAP characters) so a long
# token crossing the end is seen whole. Redaction can shrink the text: when
# the redacted window leaves fewer than cap + 256 characters, the window
# doubles (up to _MAX_WINDOW) rather than ever dropping stored text. Growth
# is paid from one allowance per hook call, so padding cannot multiply the cost.
_MARGIN = 512
_SNAP = 4096
_MAX_WINDOW = 1 << 16
_GROW_ALLOWANCE = 262_144

# Credential shapes beyond _SECRET, redacted in the same places. Kept apart
# from _SECRET because scan.py embeds _SECRET to judge config files at rest,
# where a "password=" line is not a finding. Every pattern is linear: no
# nested quantifier, each character is consumed once per match.
# userinfo of a URL, up to the LAST "@" of the authority (a password may hold
# "@"); the user may be empty (redis://:pw@host).
_URL_CRED = re.compile(r"(?<=://)[^\s/:@]*:[^\s/]+(?=@)")
_CRED_NAMES = (r"password|passwd|pwd|secret[_-]?key|private[_-]?key|secret|"
               r"api[_-]?key|access[_-]?key|auth[_-]?token|token")
# Quotes may be backslash-escaped: a JSON body inside a JSON string.
_ASSIGN = re.compile(
    r"((?:" + _CRED_NAMES + r")"
    r"""(?:\\?["'])?[ \t]{0,8}[:=]>?[ \t]{0,8})"""
    r"""(\\?"[^"\n]{4,}?\\?"|\\?'[^'\n]{4,}?\\?'|[^\s"',;&)]{4,})""",
    re.IGNORECASE)
# A command-line flag whose value follows after a space: --password hunter2.
_FLAG = re.compile(
    r"(--[A-Za-z0-9_-]{0,30}?(?:" + _CRED_NAMES + r")[ \t]+)"
    r"""("[^"\n]+"|'[^'\n]+'|[^\s"'-]\S*)""",
    re.IGNORECASE)
# A PEM private key: the header, RFC 1421 header lines, base64 body lines and
# the END line; also inside a JSON-escaped string (\\n between lines). Only
# body-shaped text is taken, so a bare header hides nothing after it: a body
# line is 16+ base64 characters, a shorter one only right before END. Line
# breaks between parts are bounded ({1,8}) so whitespace padding cannot make
# the match backtrack; header-line values keep to the RFC 1421 alphabet.
# Lives here, not in _SECRET: scan.py embeds _SECRET to judge config files at rest.
# A PGP key block ("PRIVATE KEY BLOCK") carries armor headers (Version:,
# Comment:, ...) whose values hold spaces and punctuation: one bounded line,
# never past a newline or a JSON-escaped one. They are redacted with the block
# (operator, 2026-12-06: a Comment can hold a name or email); text after an
# armor key on the same line is hidden with it, but never a following line.
_NL = r"(?:\s|\\[nr])"
_PEM_KEY = re.compile(
    r"-----BEGIN[ A-Z]*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:" + _NL + r"{1,8}(?:Proc-Type|DEK-Info):[ \t]*[A-Za-z0-9,-]*)*"
    r"(?:" + _NL + r"{1,8}(?:Version|Comment|Hash|Charset|MessageID):[^\r\n\\]{0,100})*"
    r"(?:" + _NL + r"{1,8}[A-Za-z0-9+/=]{16,})*"
    r"(?:" + _NL + r"{1,8}[A-Za-z0-9+/=]{1,15}(?=" + _NL + r"{0,8}-----END))?"
    r"(?:" + _NL + r"{0,8}-----END[ A-Z]*PRIVATE KEY(?: BLOCK)?-----)?")
# Hook-only shapes (plan 025 slice B), each behind a substring gate in _scrub.
# Not in _SECRET: scan.py would raise a finding on a public web key, a quoted
# header example, or a certificate-adjacent value that is no secret at rest.
_AIZA = re.compile(r"AIza[A-Za-z0-9_-]{35,}")                  # Google API key
_BASIC = re.compile(r"(authorization\W{1,8}basic[ \t]+)[A-Za-z0-9+/]{8,}={0,2}",
                    re.IGNORECASE)                             # HTTP Basic credentials
_ATLAS = re.compile(r"[A-Za-z0-9]{14}\.atlasv1\.[A-Za-z0-9_=-]{60,}")  # Terraform Cloud token
# kubeconfig client-key-data: base64 of "-----BEGIN [RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP ]PRIVATE KEY"
# (the certificate header is not in the list); a wrapped value continues on
# following lines of 16+ base64 characters.
_KUBE_KEY = re.compile(
    r"LS0tLS1CRUdJTi(?:BQUklWQVRF|BSU0EgUFJJ|BFQyBQUklW|BEU0EgUFJJ|BPUEVOU1NI"
    r"|BFTkNSWVBU|BQR1AgUFJJ)[A-Za-z0-9+/=]*"
    r"(?:(?:\r?\n|\\(?:r\\)?n|\\\r?\n)[ \t]{0,40}[A-Za-z0-9+/=]{16,})*")
# curl's user:password (-u, a cluster ending in u such as -sSu, -U, --user,
# --proxy-user) and --oauth2-bearer value. Only a flag within _CURL_REACH
# characters of a "curl" in the same command counts: `docker run -u 1000:1000`
# is the same shape. A capital U inside a cluster is no user flag (-XPUT).
# Found by the flag, not by "curl", so repeated "curl" text costs one pass.
_CURL_FLAG = re.compile(
    r"(?<=\s)-(?:[A-Za-z]*u[ \t=]*|U[ \t=]+|-user[ \t=]+|-proxy-user[ \t=]+|-oauth2-bearer[ \t=]+)"
    r"""("[^"\n]+"|'[^'\n]+'|[^\s"']+)""")
_CURL_REACH = 4000
# "curl" as a word: "curlExit" or "mycurl" does not open a curl command.
_CURL_WORD = re.compile(r"(?<![A-Za-z0-9_])curl(?![A-Za-z0-9_])")
# One shell command from a "curl": up to the first ;, |, && or "& " or unescaped
# newline that is outside quotes. A ; | or & inside a quoted header or body
# (Content-Type: a/b; charset=x) or a URL query (?a=1&b=2) does not end it; an
# unterminated quote runs to the end, so a cut command is still redacted.
_CMD_CHUNK = re.compile(
    r"""(?:\\"(?:(?!\\").)*\\"|\\[\s\S]|'[^']*(?:'|\Z)|"(?:[^"\\]|\\[\s\S])*(?:"|\Z)"""
    r"""|[^'"|;&\\\n]|&(?=[^&\s]))*""", re.S)
# Azure SAS: the signature is the secret; sv=<date> marks the URL as one.
_SAS_VERSION = re.compile(r"sv=20\d\d-\d\d-\d\d")
_SAS_SIG = re.compile(r"([?&]sig=)[A-Za-z0-9%+/_-]{30,}")
# Docker config.json "auth": base64 of user:password (also inside a JSON string).
_DOCKER_AUTH = re.compile(r'(\\?"auth\\?"[ \t]*:[ \t]*\\?")[A-Za-z0-9+/]{12,}={0,2}')
# A credential opener whose quoted value is still open at the end of the
# scanned text: the window ended inside the value (plan 021 rev 13).
_OPEN_VALUE = re.compile(
    r"(?:(?:" + _CRED_NAMES + r")(?:\\?[\"'])?[ \t]{0,8}[:=]>?[ \t]{0,8}"
    r"|--[A-Za-z0-9_-]{0,30}?(?:" + _CRED_NAMES + r")[ \t]+)\\?\Z",
    re.IGNORECASE)
# A dict key that names a credential: its string value is redacted whole.
_CRED_KEY = re.compile(r"(?:" + _CRED_NAMES + r"|authorization)\Z", re.IGNORECASE)
# US SSN: not area 000, 666 or 9xx; not group 00; not serial 0000.
_SSN = re.compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")
# Substrings a text must hold for _ASSIGN / _FLAG to match: a C-speed
# prefilter, because these patterns cost ~0.1 ms per 2.5 KB when run blind.
_CRED_HINTS = ("pass", "pwd", "secret", "token", "key")
_DIGIT_DASH = re.compile(r"\d-")
_SPACE = re.compile(r"\s")


def _redact_curl(s):
    """s with the value of each curl credential flag redacted."""
    out, last = [], 0
    start = end = -1            # the command last measured: s[start:end]
    words = [w.start() for w in _CURL_WORD.finditer(s)]
    if not words:
        return s
    for m in _CURL_FLAG.finditer(s):
        k = bisect.bisect_left(words, m.start()) - 1     # the last "curl" before the flag
        if k < 0 or words[k] < m.start() - _CURL_REACH:
            continue
        i = words[k]
        if not start <= i <= end:
            start, end = i, _CMD_CHUNK.match(s, i).end()
        if m.start() <= end:
            out.append(s[last:m.start(1)])
            out.append("<redacted>")
            last = m.end()
    if not out:
        return s
    out.append(s[last:])
    return "".join(out)


def _scrub(s):
    """_SECRET plus the shapes above: every kept character passes through it."""
    if "-----BEGIN" in s:
        s = _PEM_KEY.sub("<redacted>", s)
    s = _SECRET.sub("<redacted>", s)
    # Gates are C-speed substring tests. low is taken once, before the subs
    # below: they only remove text, so a gate that fires on it is never wrong.
    low = s.lower()
    if "AIza" in s:
        s = _AIZA.sub("<redacted>", s)
    if "basic" in low:
        s = _BASIC.sub(r"\1<redacted>", s)
    if ".atlasv1." in s:
        s = _ATLAS.sub("<redacted>", s)
    if "LS0tLS1CRUdJTi" in s:
        s = _KUBE_KEY.sub("<redacted>", s)
    if "curl" in s:
        s = _redact_curl(s)
    if "sig=" in s and _SAS_VERSION.search(s):
        s = _SAS_SIG.sub(r"\1<redacted>", s)
    if 'auth"' in s or 'auth\\"' in s:
        s = _DOCKER_AUTH.sub(r"\1<redacted>", s)
    if "://" in s and "@" in s:
        s = _URL_CRED.sub("<redacted>", s)
    if any(h in low for h in _CRED_HINTS):
        if "=" in s or ":" in s:
            s = _ASSIGN.sub(r"\1<redacted>", s)
        if "--" in s:
            s = _FLAG.sub(r"\1<redacted>", s)
    if _DIGIT_DASH.search(s):
        s = _SSN.sub("<redacted>", s)
    return s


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


def _scrub_window(s):
    canon = _canonical(s)
    if canon != s:
        red_c = _scrub(canon)
        if red_c != canon:
            # A secret only visible after folding (zero-width split,
            # fullwidth homoglyph, bidi override). Store the redacted
            # canonical view — losing the original bytes is the right
            # trade for a secret; benign non-ASCII takes the raw path.
            return red_c
    return _scrub(s)


def _redact(obj, cap, room=None):
    """(kept text, text was lost) for one string. room is the call's shared
    growth allowance, a one-item list; None means a fresh one."""
    if room is None:
        room = [_GROW_ALLOWANCE]
    n = len(obj)
    w = cap + _MARGIN
    prev = None
    while True:
        e = n
        if w < n:
            m = _SPACE.search(obj, w, w + _SNAP)
            e = min(n, m.start() if m else w + _SNAP)
        if prev is not None:
            room[0] -= e - prev
        red = _scrub_window(obj[:e])
        if e >= n or len(red) >= cap + 256 or w >= _MAX_WINDOW or room[0] <= 0:
            break
        prev = e
        w = min(max(w, e) * 2, _MAX_WINDOW)
    if e < n:
        red = _close_open_value(red)
    return red[:cap], e < n or len(red) > cap


def _close_open_value(red):
    """The window ended inside a quoted credential value: redact it to the end.
    Its opening quote is the last quote of its kind, with no newline after it."""
    for q in '"\'':
        i = red.rfind(q)
        if i >= 0 and "\n" not in red[i:] and _OPEN_VALUE.search(red[max(0, i - 80):i]):
            return red[:i + 1] + "<redacted>"
    return red


def _is_credential(v):
    """A value stored under a credential-named key: a string of 4+ characters,
    or a list holding one."""
    if isinstance(v, str):
        return len(v) >= 4
    return isinstance(v, list) and any(isinstance(x, str) and len(x) >= 4 for x in v)


def _redact_whole(v, path, cap, cuts, depth, room):
    """A credential value stored as <redacted>. One that is longer than the cap
    is still marked cut with its original length: what it was is not kept."""
    if depth > 6:
        return "<deep>"
    if isinstance(v, list):
        return [_redact_whole(x, path + (str(i),), cap, cuts, depth + 1, room)
                if _is_credential(x)
                else _walk(x, cap, path + (str(i),), cuts, depth + 1, room)
                for i, x in enumerate(v[:50])]
    if cuts is not None and len(v) > cap:
        cuts[".".join(path)] = len(v)
    return "<redacted>"


def _walk(obj, cap, path, cuts, depth=0, room=None):
    """Redacted copy of obj, every string held to cap. When cuts is a dict,
    each string that lost text is recorded in it under its dotted path."""
    if depth > 6:
        return "<deep>"
    if room is None:
        room = [_GROW_ALLOWANCE]
    if isinstance(obj, str):
        red, lost = _redact(obj, cap, room)
        if cuts is not None and lost:
            cuts[".".join(path)] = len(obj)
        return red
    if isinstance(obj, dict):
        out = {}
        for k, v in list(obj.items())[:50]:
            key = _walk(str(k), 100, path, None, depth + 1, room)
            if _CRED_KEY.search(key) and _is_credential(v):
                out[key] = _redact_whole(v, path + (key,), cap, cuts, depth + 1, room)
            else:
                out[key] = _walk(v, cap, path + (key,), cuts, depth + 1, room)
        return out
    if isinstance(obj, list):
        return [_walk(v, cap, path + (str(i),), cuts, depth + 1, room)
                for i, v in enumerate(obj[:50])]
    return obj


def _clean(obj, depth=0):
    return _walk(obj, _MAX_STR, (), None, depth)


def clean_input(obj):
    """(cleaned, cuts) for a call's tool input (plan 021, interface I1).

    cleaned is _clean(obj). cuts maps the dotted path of each string that
    lost text (stored dict key or list index per segment, "" for a top-level
    string) to its original length."""
    cuts = {}
    return _walk(obj, _MAX_STR, (), cuts), cuts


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
            ev["bound"] = _MAX_STR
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
