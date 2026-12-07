#!/usr/bin/env python3
"""T1101 guards: plugin version bumps carry the baseline forward —
identical content under a renamed cache version root is not drift;
superseded version keys purge instead of lingering or tombstoning.

Run: python3 tests/test_drift_carry_forward.py
"""

import json
import os
import shutil
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from llmsnitch import scan, store           # noqa: E402
from tests._seams import run, with_tmp      # noqa: E402
from tests.test_scan_scope import _as_home  # noqa: E402


def _plugin(t, ver, body="hi\n", extra=None):
    """Install exactly one cache version (old dirs stay on disk)."""
    d = t / ".claude" / "plugins" / "cache" / "mkt" / "plug" / ver
    s = d / "skills" / "s"
    s.mkdir(parents=True)
    (s / "SKILL.md").write_text("---\nname: s\n---\n" + body)
    if extra:
        e = d / "skills" / extra
        e.mkdir(parents=True)
        (e / "SKILL.md").write_text("---\nname: n\n---\nnew\n")
    (t / ".claude" / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"plug@mkt": [
            {"installPath": str(d), "version": ver}]}}))


def _drift_rows():
    return [f for f in scan.run_scan(None, False, "manual")[1]
            if f["rule_id"].startswith("drift_")]


def _baseline():
    return json.loads((store.base_dir() / "baseline.json").read_text())


def test_identical_bump_is_silent_and_purges():
    def body(t, delivered, errors):
        def inner():
            os.chdir(t / "empty")
            _plugin(t, "1.0.0")
            assert _drift_rows() == []          # first scan seeds silently
            b1 = _baseline()
            old_key = next(k for k in b1 if "/1.0.0/" in k)
            _plugin(t, "2.0.0")                 # same content, new root
            assert _drift_rows() == []
            b2 = _baseline()
            new_key = old_key.replace("/1.0.0/", "/2.0.0/")
            assert new_key in b2 and old_key not in b2, sorted(b2)
            assert (b2[new_key]["first_seen_ts"]
                    == b1[old_key]["first_seen_ts"])
        (t / "empty").mkdir()
        _as_home(t, inner)
    with_tmp(body, store=True)


def test_changed_bump_says_changed_and_added():
    def body(t, delivered, errors):
        def inner():
            os.chdir(t / "empty")
            _plugin(t, "1.0.0")
            _drift_rows()
            _plugin(t, "2.0.0", body="edited\n", extra="n")
            drift = sorted((f["rule_id"], f["artifact"])
                           for f in _drift_rows())
            assert [r for r, _ in drift] == ["drift_added",
                                             "drift_changed"], drift
            assert "/2.0.0/" in drift[0][1] and "/n/" in drift[0][1], drift
            assert "/2.0.0/" in drift[1][1] and "/s/" in drift[1][1], drift
        (t / "empty").mkdir()
        _as_home(t, inner)
    with_tmp(body, store=True)


def test_bump_pairs_against_live_versions_too():
    """gate-1101 probe l: with two live installs, replacing one with a
    version identical to the STILL-LIVE other carries forward silently
    instead of paging a false HIGH drift_changed."""
    def body(t, delivered, errors):
        def inner():
            os.chdir(t / "empty")
            cache = t / ".claude" / "plugins" / "cache" / "mkt" / "plug"

            def ver(v, body="same\n"):
                s = cache / v / "skills" / "s"
                s.mkdir(parents=True)
                (s / "SKILL.md").write_text("---\nname: s\n---\n" + body)

            def install(*vers):
                (t / ".claude" / "plugins" /
                 "installed_plugins.json").write_text(json.dumps(
                     {"plugins": {"plug@mkt": [
                         {"installPath": str(cache / v)} for v in vers]}}))
            # 1.0.0 differs: pre-fix superseded-only pairing must mismatch
            ver("1.0.0", "old\n")
            ver("2.0.0")
            install("1.0.0", "2.0.0")
            assert _drift_rows() == []
            shutil.rmtree(cache / "1.0.0")
            ver("3.0.0")
            install("2.0.0", "3.0.0")
            assert _drift_rows() == []
            b = _baseline()
            assert not [k for k in b if "/1.0.0/" in k], sorted(b)
            assert [k for k in b if "/3.0.0/" in k], sorted(b)
        (t / "empty").mkdir()
        _as_home(t, inner)
    with_tmp(body, store=True)


if __name__ == "__main__":
    sys.exit(run(globals()))
