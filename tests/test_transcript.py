#!/usr/bin/env python3
"""Tests for llmsnitch.transcript — pricing table, usage parsing, dedupe.

Run: python3 tests/test_transcript.py
"""

import json
import os
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import transcript  # noqa: E402

M = 1_000_000


def _near(a, b):
    return abs(a - b) < 1e-6


def _cost(model, i=0, o=0, r=0, c=0, c1h=None):
    t = {"input": i, "output": o, "cache_read": r, "cache_create": c}
    if c1h is not None:
        t["cache_create_1h"] = c1h
    return transcript.estimate_cost({model: t})


def _write(path, rows):
    with open(path, "w") as f:
        for r in rows:
            f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")


# --- Pricing table: every named row ------------------------------------------

def test_opus_5_5_pricing():
    cost, _, unknown = _cost("claude-opus-5-5", i=M, o=M, r=M, c=M)
    assert not unknown
    assert _near(cost, 4 + 20 + 0.20 + 5.0), cost   # read=0.05x, create=1.25x

def test_opus_5_pricing():
    cost, _, unknown = _cost("claude-opus-5", i=M, o=M, r=M)
    assert not unknown
    assert _near(cost, 5 + 25 + 0.50), cost   # 5*0.10 read

def test_fable_5_1_pricing():
    cost, _, unknown = _cost("claude-fable-5-1", i=M, r=M)
    assert not unknown
    assert _near(cost, 10 + 0.25), cost   # read=0.025x

def test_mythos_5_1_pricing():
    cost, _, unknown = _cost("claude-mythos-5-1", o=M)
    assert not unknown
    assert _near(cost, 50.0), cost

def test_fable_5_pricing():
    cost, _, unknown = _cost("claude-fable-5", i=M, r=M)
    assert not unknown
    assert _near(cost, 10 + 1.0), cost   # read=0.10x

def test_mythos_5_pricing():
    cost, _, unknown = _cost("claude-mythos-5", i=M, o=M)
    assert not unknown
    assert _near(cost, 10 + 50), cost

def test_sonnet_5_5_pricing():
    cost, _, unknown = _cost("claude-sonnet-5-5", i=M, o=M)
    assert not unknown
    assert _near(cost, 12.0), cost

def test_sonnet_5_pricing():
    cost, _, unknown = _cost("claude-sonnet-5", i=M, o=M)
    assert not unknown
    assert _near(cost, 12.0), cost

def test_sonnet_4_6_pricing():
    cost, _, unknown = _cost("claude-sonnet-4-6", i=M, o=M, r=M)
    assert not unknown
    assert _near(cost, 3 + 15 + 3 * 0.10), cost   # 18.3

def test_sonnet_4_5_pricing():
    cost, _, unknown = _cost("claude-sonnet-4-5", i=M, o=M)
    assert not unknown
    assert _near(cost, 18.0), cost

def test_sonnet_4_pricing():
    cost, _, unknown = _cost("claude-sonnet-4", i=M, o=M)
    assert not unknown
    assert _near(cost, 18.0), cost

def test_haiku_5_5_pricing():
    cost, _, unknown = _cost("claude-haiku-5-5", i=M, o=M)
    assert not unknown
    assert _near(cost, 0.60), cost

def test_haiku_4_5_pricing():
    cost, _, unknown = _cost("claude-haiku-4-5", i=M, o=M)
    assert not unknown
    assert _near(cost, 6.0), cost

def test_opus_4_8_pricing():
    cost, _, unknown = _cost("claude-opus-4-8", i=M)
    assert not unknown
    assert _near(cost, 5.0), cost

def test_opus_4_7_pricing():
    cost, _, unknown = _cost("claude-opus-4-7", i=M)
    assert not unknown
    assert _near(cost, 5.0), cost

def test_opus_4_6_pricing():
    cost, _, unknown = _cost("claude-opus-4-6", i=M)
    assert not unknown
    assert _near(cost, 5.0), cost

def test_opus_4_5_pricing():
    cost, _, unknown = _cost("claude-opus-4-5", i=M)
    assert not unknown
    assert _near(cost, 5.0), cost

def test_opus_4_1_pricing():
    cost, _, unknown = _cost("claude-opus-4-1", i=M)
    assert not unknown
    assert _near(cost, 15.0), cost

def test_opus_4_pricing():
    cost, _, unknown = _cost("claude-opus-4", i=M)
    assert not unknown
    assert _near(cost, 15.0), cost


# --- Prefix ordering ----------------------------------------------------------

def test_opus_5_5_beats_opus_5():
    """claude-opus-5-5 must use its own row (4$/MTok), not claude-opus-5 (5$)."""
    cost, _, _ = _cost("claude-opus-5-5", i=M)
    assert _near(cost, 4.0), cost

def test_opus_5_not_confused_with_opus_5_5():
    """claude-opus-5 must use 5$/MTok, not fall to opus-5-5 row."""
    cost, _, _ = _cost("claude-opus-5", i=M)
    assert _near(cost, 5.0), cost

def test_opus_4_1_not_matched_by_opus_4():
    """claude-opus-4-1 must hit 15$/MTok, not the generic claude-opus-4."""
    cost, _, unknown = _cost("claude-opus-4-1", i=M)
    assert not unknown
    assert _near(cost, 15.0), cost

def test_opus_4_8_not_matched_by_opus_4_1():
    """claude-opus-4-8 is 5$/MTok and must not slip to the opus-4-1 (15$) row."""
    cost, _, unknown = _cost("claude-opus-4-8", i=M)
    assert not unknown
    assert _near(cost, 5.0), cost

def test_sonnet_5_5_beats_sonnet_5():
    cost55, _, _ = _cost("claude-sonnet-5-5", i=M)
    cost5, _, _ = _cost("claude-sonnet-5", i=M)
    assert _near(cost55, 2.0) and _near(cost5, 2.0)   # same rate, different rows

def test_fable_5_1_beats_fable_5():
    """fable-5-1 has 0.025x read; fable-5 has 0.10x read."""
    cost1, _, _ = _cost("claude-fable-5-1", r=M)
    cost5, _, _ = _cost("claude-fable-5", r=M)
    assert _near(cost1, 10 * 0.025), cost1   # 0.25
    assert _near(cost5, 10 * 0.10), cost5    # 1.0


# --- Date-suffixed model ids --------------------------------------------------

def test_date_suffixed_opus_4_1():
    """claude-opus-4-1-20250805 matches claude-opus-4-1 prefix (15$/MTok)."""
    cost, _, unknown = _cost("claude-opus-4-1-20250805", i=M)
    assert not unknown
    assert _near(cost, 15.0), cost

def test_date_suffixed_opus_5_5():
    """Date suffix on opus-5-5 still resolves to 4$/MTok."""
    cost, _, unknown = _cost("claude-opus-5-5-20260101", i=M)
    assert not unknown
    assert _near(cost, 4.0), cost

def test_date_suffixed_sonnet_4_6():
    cost, _, unknown = _cost("claude-sonnet-4-6-20250101", i=M)
    assert not unknown
    assert _near(cost, 3.0), cost


# --- Unknown model default ----------------------------------------------------

def test_unknown_model_default():
    cost, tokens, unknown = _cost("weird-model-x", i=M, r=M, c=M)
    # sonnet-tier: 3 + 3*0.10 + 3*1.25 = 7.05
    assert _near(cost, 7.05), cost
    assert unknown
    assert tokens == 3 * M

def test_no_claude_prefix_is_unknown():
    """A model without the 'claude-' prefix never matches the table."""
    _, _, unknown = _cost("fable-5", i=M)
    assert unknown


# --- Cache read multipliers ---------------------------------------------------

def test_cache_read_fable_5_1_is_0025x():
    cost, _, _ = _cost("claude-fable-5-1", i=M, r=M)
    assert _near(cost, 10 + 10 * 0.025), cost

def test_cache_read_mythos_5_1_is_0025x():
    cost, _, _ = _cost("claude-mythos-5-1", i=M, r=M)
    assert _near(cost, 10 + 10 * 0.025), cost

def test_cache_read_opus_5_5_is_005x():
    cost, _, _ = _cost("claude-opus-5-5", r=M)
    assert _near(cost, 4 * 0.05), cost   # 0.20

def test_cache_read_standard_010x():
    cost, _, _ = _cost("claude-opus-5", r=M)
    assert _near(cost, 5 * 0.10), cost   # 0.50


# --- Cache write: 5-min (1.25x) vs 1-hour (2.0x) -----------------------------

def test_cache_create_5m_is_125x():
    cost, _, _ = _cost("claude-opus-5-5", c=M)
    assert _near(cost, 4 * 1.25), cost   # 5.0

def test_cache_create_1h_is_2x():
    cost, _, _ = _cost("claude-opus-5-5", c1h=M)
    assert _near(cost, 4 * 2.0), cost   # 8.0

def test_cache_create_both_tiers():
    cost, _, _ = _cost("claude-fable-5-1", c=M, c1h=M)
    assert _near(cost, 10 * 1.25 + 10 * 2.0), cost   # 12.5 + 20

def test_cache_create_1h_absent_tolerated():
    """estimate_cost with no cache_create_1h key (older callers) must not fail."""
    totals = {"claude-sonnet-4-6": {"input": M, "output": 0,
                                     "cache_read": 0, "cache_create": 0}}
    cost, tokens, _ = transcript.estimate_cost(totals)
    assert _near(cost, 3.0), cost
    assert tokens == M


# --- usage_from_transcript ----------------------------------------------------

def test_missing_file_returns_empty():
    with tempfile.TemporaryDirectory() as td:
        result = transcript.usage_from_transcript(os.path.join(td, "nope.jsonl"))
        assert result == {}

def test_garbage_lines_skipped():
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        _write(p, ["garbage", "not json {{{", '{"ok": true}'])
        assert transcript.usage_from_transcript(p) == {}

def test_synthetic_model_skipped():
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        _write(p, [{"type": "assistant", "message": {
            "model": "<synthetic>",
            "usage": {"input_tokens": 999, "output_tokens": 999}}}])
        assert "<synthetic>" not in transcript.usage_from_transcript(p)

def test_dedupe_same_message_id_and_request_id():
    """Three lines with the same (message.id, requestId) count once."""
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        row = {"type": "assistant", "requestId": "r1", "message": {
            "id": "msg_1", "model": "claude-sonnet-4-6",
            "usage": {"input_tokens": 100, "output_tokens": 10}}}
        _write(p, [row, row, row])
        s = transcript.usage_from_transcript(p).get("claude-sonnet-4-6", {})
        assert s.get("input") == 100 and s.get("output") == 10, s

def test_different_request_ids_are_not_deduped():
    """Same message.id but different requestId → each line counts."""
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        _write(p, [
            {"type": "assistant", "requestId": "r1", "message": {
                "id": "msg_1", "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 10, "output_tokens": 1}}},
            {"type": "assistant", "requestId": "r2", "message": {
                "id": "msg_1", "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 10, "output_tokens": 1}}},
        ])
        s = transcript.usage_from_transcript(p).get("claude-sonnet-4-6", {})
        assert s.get("input") == 20, s

def test_id_less_lines_all_count():
    """Lines without message.id each count regardless of content similarity."""
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        row = {"type": "assistant", "message": {
            "model": "claude-sonnet-4-6",
            "usage": {"input_tokens": 1, "output_tokens": 1}}}
        _write(p, [row, row])
        s = transcript.usage_from_transcript(p).get("claude-sonnet-4-6", {})
        assert s.get("input") == 2, s

def test_cache_creation_ephemeral_split_used():
    """When usage.cache_creation carries ephemeral sub-keys, use them."""
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        _write(p, [{"type": "assistant", "requestId": "r1", "message": {
            "id": "msg_1", "model": "claude-opus-5-5",
            "usage": {
                "input_tokens": 5, "output_tokens": 1,
                "cache_read_input_tokens": 7,
                "cache_creation_input_tokens": 80,
                "cache_creation": {"ephemeral_5m_input_tokens": 30,
                                   "ephemeral_1h_input_tokens": 50}}}}])
        o = transcript.usage_from_transcript(p).get("claude-opus-5-5", {})
        assert o.get("cache_create") == 30, o
        assert o.get("cache_create_1h") == 50, o

def test_cache_creation_no_split_goes_to_5m():
    """Without ephemeral split, all of cache_creation_input_tokens is 5-min."""
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        _write(p, [{"type": "assistant", "message": {
            "model": "claude-sonnet-4-6",
            "usage": {"input_tokens": 0, "output_tokens": 0,
                      "cache_creation_input_tokens": 100}}}])
        s = transcript.usage_from_transcript(p).get("claude-sonnet-4-6", {})
        assert s.get("cache_create") == 100, s
        assert s.get("cache_create_1h") == 0, s

def test_total_tokens_includes_all_five_counters():
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        _write(p, [{"type": "assistant", "message": {
            "model": "claude-opus-5-5",
            "usage": {"input_tokens": 1, "output_tokens": 2,
                      "cache_read_input_tokens": 3,
                      "cache_creation": {"ephemeral_5m_input_tokens": 4,
                                         "ephemeral_1h_input_tokens": 5}}}}])
        _, tokens, _ = transcript.estimate_cost(
            transcript.usage_from_transcript(p))
        assert tokens == 1 + 2 + 3 + 4 + 5, tokens

def test_multi_model_transcript():
    """Different models are tracked in separate buckets."""
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        _write(p, [
            {"type": "assistant", "message": {
                "model": "claude-opus-5-5",
                "usage": {"input_tokens": 100, "output_tokens": 0}}},
            {"type": "assistant", "message": {
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 200, "output_tokens": 0}}},
        ])
        tot = transcript.usage_from_transcript(p)
        assert tot["claude-opus-5-5"]["input"] == 100
        assert tot["claude-sonnet-4-6"]["input"] == 200

def test_full_oracle_scenario():
    """Mirrors c12_cost.py dedupe + synthetic + id-less scenario end-to-end."""
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "t.jsonl")
        rows = []
        for _ in range(3):
            rows.append({"type": "assistant", "requestId": "r1", "message": {
                "id": "msg_1", "model": "claude-opus-5-5",
                "usage": {"input_tokens": 100, "output_tokens": 10}}})
        rows.append({"type": "assistant", "requestId": "r2", "message": {
            "id": "msg_2", "model": "claude-opus-5-5",
            "usage": {"input_tokens": 5, "output_tokens": 1,
                      "cache_read_input_tokens": 7,
                      "cache_creation_input_tokens": 80,
                      "cache_creation": {"ephemeral_5m_input_tokens": 30,
                                         "ephemeral_1h_input_tokens": 50}}}})
        rows.append({"type": "assistant", "message": {
            "model": "<synthetic>",
            "usage": {"input_tokens": 999, "output_tokens": 999}}})
        for _ in range(2):
            rows.append({"type": "assistant", "message": {
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 1, "output_tokens": 1}}})
        _write(p, rows + ["garbage"])
        tot = transcript.usage_from_transcript(p)
        assert "<synthetic>" not in tot
        o = tot.get("claude-opus-5-5", {})
        assert o.get("input") == 105 and o.get("output") == 11, o
        assert o.get("cache_read") == 7, o
        assert o.get("cache_create") == 30 and o.get("cache_create_1h") == 50, o
        s = tot.get("claude-sonnet-4-6", {})
        assert s.get("input") == 2, s


if __name__ == "__main__":
    from tests._seams import run
    sys.exit(run(globals()))
