#!/usr/bin/env python3
"""Tests for llmsnitch.transcript — usage parsing, dedupe.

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


def _write(path, rows):
    with open(path, "w") as f:
        for r in rows:
            f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")


# --- usage_from_transcript ---


# --- Prefix ordering ----------------------------------------------------------


# --- Date-suffixed model ids --------------------------------------------------


# --- Unknown model default ----------------------------------------------------


# --- Cache read multipliers ---------------------------------------------------


# --- Cache write: 5-min (1.25x) vs 1-hour (2.0x) -----------------------------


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
        tokens = transcript.total_tokens(transcript.usage_from_transcript(p))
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
    """Dedupe + synthetic + id-less scenario end-to-end."""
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
