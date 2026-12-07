"""Token usage per model from a Claude Code transcript (JSONL).

The transcript path arrives in every hook payload; assistant messages carry
`message.usage` and `message.model`. Counts only — llmsnitch is a tripwire,
not a meter, and never prices anything. No network, ever.
"""

import json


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



def total_tokens(totals):
    return sum(sum(t.values()) for t in totals.values())
