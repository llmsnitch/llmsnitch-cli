"""Token usage + cost from a Claude Code transcript (JSONL).

The transcript path arrives in every hook payload; assistant messages carry
`message.usage` and `message.model`. Cost is an offline estimate from the
pricing table below — edit it when prices change, or override per-call.
No network, ever.
"""

import json

# $ per million tokens: (prefix, input, output, cache_read_multiplier).
# Rates cached 2026-10-06 from the claude-api skill. Matched by longest
# prefix of the model id (case-insensitive), so claude-opus-4-8 beats
# claude-opus-4. cache_write = input * 1.25 (5-min TTL) or * 2.0 (1-hour TTL).
PRICING = [
    # ---- generation 5 -------------------------------------------------------
    ("claude-mythos-5-1",  10.0,  50.0, 0.025),  # 17 chars
    ("claude-sonnet-5-5",   2.0,  10.0, 0.10),   # 17 chars
    ("claude-sonnet-4-6",   3.0,  15.0, 0.10),   # 17 chars
    ("claude-sonnet-4-5",   3.0,  15.0, 0.10),   # 17 chars
    ("claude-fable-5-1",   10.0,  50.0, 0.025),  # 16 chars
    ("claude-haiku-5-5",    0.10,  0.50, 0.10),  # 16 chars
    ("claude-haiku-4-5",    1.0,   5.0, 0.10),   # 16 chars
    ("claude-opus-5-5",     4.0,  20.0, 0.05),   # 15 chars
    ("claude-opus-4-8",     5.0,  25.0, 0.10),   # 15 chars
    ("claude-opus-4-7",     5.0,  25.0, 0.10),   # 15 chars
    ("claude-opus-4-6",     5.0,  25.0, 0.10),   # 15 chars
    ("claude-opus-4-5",     5.0,  25.0, 0.10),   # 15 chars
    ("claude-opus-4-1",    15.0,  75.0, 0.10),   # 15 chars
    ("claude-mythos-5",    10.0,  50.0, 0.10),   # 15 chars
    ("claude-sonnet-5",     2.0,  10.0, 0.10),   # 15 chars
    ("claude-sonnet-4",     3.0,  15.0, 0.10),   # 15 chars
    ("claude-fable-5",     10.0,  50.0, 0.10),   # 14 chars
    ("claude-opus-5",       5.0,  25.0, 0.10),   # 13 chars
    ("claude-opus-4",      15.0,  75.0, 0.10),   # 13 chars
]
# Sorted longest first so a specific model never falls through to a shorter prefix.
_PRICING_SORTED = sorted(PRICING, key=lambda r: -len(r[0]))

_DEFAULT = (3.0, 15.0, 0.10)  # unknown model → sonnet-tier, flagged in output


def _prices(model):
    """(inp, out, read_mult, unknown) for a model id."""
    m = (model or "").lower()
    for prefix, inp, out, read_mult in _PRICING_SORTED:
        if m.startswith(prefix):
            return inp, out, read_mult, False
    return _DEFAULT[0], _DEFAULT[1], _DEFAULT[2], True


def usage_from_transcript(path):
    """{model: {input, output, cache_read, cache_create, cache_create_1h}}
    summed over the transcript. Tolerates unreadable files and bad lines
    (missing file → {}). Dedupes lines sharing (message.id, requestId):
    count each pair once; lines without message.id each count.
    Skips model '<synthetic>'."""
    totals = {}
    seen = set()  # (message.id, requestId) pairs already counted
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError:
        return totals
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = obj.get("message") if isinstance(obj, dict) else None
        if not isinstance(msg, dict):
            continue
        u = msg.get("usage")
        if not isinstance(u, dict):
            continue
        model = msg.get("model") or "unknown"
        if model == "<synthetic>":
            continue
        # An API response split across content-block lines shares (id, requestId)
        # and carries identical usage; count the pair once.
        mid = msg.get("id")
        if mid is not None:
            key = (mid, obj.get("requestId"))
            if key in seen:
                continue
            seen.add(key)
        t = totals.setdefault(model, {
            "input": 0, "output": 0,
            "cache_read": 0, "cache_create": 0, "cache_create_1h": 0,
        })
        t["input"] += int(u.get("input_tokens") or 0)
        t["output"] += int(u.get("output_tokens") or 0)
        t["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
        # Cache creation: use the ephemeral TTL split when present; otherwise
        # all of cache_creation_input_tokens is treated as 5-minute.
        cc = u.get("cache_creation") or {}
        if (cc.get("ephemeral_5m_input_tokens") is not None
                or cc.get("ephemeral_1h_input_tokens") is not None):
            t["cache_create"] += int(cc.get("ephemeral_5m_input_tokens") or 0)
            t["cache_create_1h"] += int(cc.get("ephemeral_1h_input_tokens") or 0)
        else:
            t["cache_create"] += int(u.get("cache_creation_input_tokens") or 0)
    return totals


def estimate_cost(totals):
    """(cost_usd rounded to 4 dp, total_tokens, any_unknown_model) from
    usage totals. Tolerates dicts without 'cache_create_1h' (older callers)."""
    cost = 0.0
    tokens = 0
    unknown = False
    for model, t in totals.items():
        inp, out, read_mult, was_default = _prices(model)
        unknown = unknown or was_default
        c1h = t.get("cache_create_1h", 0)
        cost += (
            t["input"] * inp
            + t["output"] * out
            + t["cache_read"] * inp * read_mult
            + t["cache_create"] * inp * 1.25
            + c1h * inp * 2.0
        ) / 1_000_000
        tokens += (t["input"] + t["output"] + t["cache_read"]
                   + t["cache_create"] + c1h)
    return round(cost, 4), tokens, unknown
