"""llmsnitch scan — cold-path config audit over agent artifacts.

  llmsnitch scan [ROOT ...] [--format text|json]
                 [--fail-on critical|high|medium]
                 [--rebaseline] [--report] [--patrol]
                 [--waive RULE_ID ARTIFACT --reason TEXT]
                 (ARTIFACT may be an fnmatch glob — quote it; * crosses /)

--report renders the LATEST STORED scan — no re-scan, no baseline
mutation — so reviewing a drift finding never destroys the evidence it
points at. It is the action every scan_finding page names.

Design: .research/scanner-survey-mvp.md Part 2. Five scan types:
discovery walk, .claude/ compromise checks, skill-manifest checks,
secret-shape audit at rest, SHA-256 drift fingerprinting. Findings land as
NDJSON under <base>/scans/<scan-id>/ exactly like sessions; exit codes
reuse the gate contract (0 pass / 1 breach / 2 operational). Read-only
over the filesystem; never runs on the hook hot path.
"""

import argparse
import fnmatch
import hashlib
import json
import os
import re
import time
from pathlib import Path

import llmsnitch

from . import hook, scanrules, store

_SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1, "info": 0}
_MAX_FILE = 1_000_000   # bytes; larger artifacts are inventoried, not read
_MAX_FILES = 4000       # walk cap; overflow reports a nonzero skipped
                        # count (truncation flag, not an exact miss tally)
_MAX_DEPTH = 6
_EVIDENCE_CAP = 180     # clawscan static_scanner.go:17 discipline
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
              "dist", "build", "target"}

_INSTRUCTION_NAMES = {"CLAUDE.md", "AGENTS.md", "GEMINI.md", ".cursorrules",
                      ".windsurfrules", "copilot-instructions.md"}
_SETTINGS_NAMES = {"settings.json", "settings.local.json",
                   "managed-settings.json"}
_SCRIPT_EXTS = {".py", ".js", ".ts", ".rb", ".ps1", ".sh"}

_HOME = str(Path.home())
_GLOB_CHARS = "*?["


def _waiver_matches(waiver_artifact, artifact):
    """True if waiver_artifact covers artifact.

    Equality short-circuit is load-bearing: fnmatchcase("a[b]c", "a[b]c")
    is False, so without it a literal path containing '[' could never be
    waived again after the first snapshot."""
    if waiver_artifact == artifact:      # literal always wins —
        return True                      # bracketed paths stay waivable
    return (any(c in waiver_artifact for c in _GLOB_CHARS)
            and fnmatch.fnmatchcase(artifact, waiver_artifact))


def _display(path):
    p = str(path)
    return "~" + p[len(_HOME):] if p.startswith(_HOME) else p


def _agent_bucket(path):
    """Territory the artifact sits in (notifier-spec Actor-bucket, light-mode
    ceiling: territory, not actors). 'unknown' outside every territory."""
    p = str(path)
    for agent, prefixes in scanrules.TERRITORIES.items():
        for pref in prefixes:
            pref = os.path.expanduser(pref)
            if p == pref or p.startswith(pref + os.sep):
                return agent
    return "unknown"


def classify(path):
    """Artifact class for a path, or None if not an agent artifact.

    Classes: skill_manifest, claude_settings, mcp_config, hook_script,
    hook_state, instruction_file, skill_script. Under a hooks dir, a file
    that is executable or carries a script extension is a hook_script
    (control surface); anything else is Hook state — data a hook writes at
    runtime (signal files, per-session markers, a config it reads back).
    Hook state is scanned for secrets only and never drift-fingerprinted
    (quiet-patrol D08)."""
    name = path.name
    parts = path.parts
    if name == "SKILL.md":
        return "skill_manifest"
    if name in _SETTINGS_NAMES and ".claude" in parts:
        return "claude_settings"
    if name == ".claude.json" or name == "claude_desktop_config.json" \
            or name == ".mcp.json" or name == "mcp.json":
        return "mcp_config"
    if "hooks" in parts and ".claude" in parts:
        if path.suffix in _SCRIPT_EXTS or os.access(path, os.X_OK):
            return "hook_script"
        return "hook_state"
    if name in _INSTRUCTION_NAMES:
        return "instruction_file"
    if path.suffix in _SCRIPT_EXTS and (
            "skills" in parts or "commands" in parts):
        return "skill_script"
    return None


def _walk(root, budget):
    """Yield files under root, depth-capped, junk-skipped, budget-limited."""
    root = Path(root)
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        if len(Path(dirpath).parts) - base_depth >= _MAX_DEPTH:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS
                       and not (d.startswith(".") and d not in
                                (".claude", ".cursor", ".codex", ".github",
                                 ".agents", ".windsurf", ".gemini"))]
        for fn in sorted(filenames):
            budget[0] -= 1        # decrement first: exhaustion must go
            if budget[0] < 0:     # negative so discover() can report it
                return
            yield Path(dirpath) / fn


def _marketplace_roots(t, keys):
    """Marketplace walk roots (T1102): a clone's uninstalled plugins are
    dead code, like the stale cache versions T705 dropped — walk the
    .claude-plugin/ manifest dir plus installed plugins' local source
    dirs. Install signal is the `<plugin>@<marketplace>` manifest keys
    (installPath never points into marketplaces/). Remote sources have no
    local dir. Missing/unreadable marketplace.json or installed manifest
    (keys is None) → the whole clone: coverage fail-open, never a skip."""
    roots = []
    for clone in sorted(t.glob("plugins/marketplaces/*")):
        try:
            doc = json.loads((clone / ".claude-plugin" /
                              "marketplace.json").read_text())
            plugs = doc["plugins"]
            if keys is None or not isinstance(plugs, list):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            roots.append(clone)
            continue
        names = {clone.name, str(doc.get("name"))}  # dir may != market name
        subs, whole = [clone / ".claude-plugin"], False
        for p in plugs:
            if (not isinstance(p, dict) or not any(
                    "%s@%s" % (p.get("name"), n) in keys for n in names)):
                continue
            src = p.get("source")
            if not isinstance(src, str):
                continue
            d = Path(os.path.normpath(str(clone / src)))
            if d == clone:
                whole = True
            elif str(d).startswith(str(clone) + os.sep) and d.is_dir():
                subs.append(d)          # normpath'd: ../ escapes rejected
        roots += [clone] if whole else subs
    return roots


def _plugin_roots(t):
    """Plugin walk roots under one territory (D10, amended by T705/T1102):
    per marketplace clone the installed plugins' source dirs (see
    _marketplace_roots); per cached plugin only the version the harness
    loads — installPath in plugins/installed_plugins.json, newest mtime
    when the manifest is silent — because stale versions are dead code and
    ~40% of the walk; then bare plugins/<name>/ layouts."""
    try:
        m = json.loads((t / "plugins" / "installed_plugins.json").read_text())
        plugmap = m.get("plugins") or {}
        installed = {e.get("installPath") for v in plugmap.values()
                     for e in (v or []) if isinstance(e, dict)}
        keys = set(plugmap)
    except (OSError, ValueError, AttributeError, TypeError):
        installed, keys = set(), None   # hostile manifest: never crash
    roots = _marketplace_roots(t, keys)
    for plug in sorted(t.glob("plugins/cache/*/*")):
        try:
            vers = sorted(v for v in plug.iterdir()
                          if v.is_dir() and not v.is_symlink())
            live = [v for v in vers if str(v) in installed]
            roots += live or sorted(vers, key=lambda v: v.stat().st_mtime)[-1:]
        except OSError:
            continue
    roots += [d for d in sorted(t.glob("plugins/*"))
              if d.name not in ("cache", "marketplaces", "data")]
    return roots


def discover(roots=None):
    """[(path, artifact_class, agent)] — the seed inventory (spec §2.2).
    Without roots: notifier-registry territories + cwd. With roots: generic
    classified walk. Returns (targets, skipped_count)."""
    budget = [_MAX_FILES]
    seen = {}

    def add(p):
        try:
            if not p.is_file() or p.is_symlink():
                return
        except OSError:
            return
        cls = classify(p)
        if cls and str(p) not in seen:
            seen[str(p)] = (p, cls, _agent_bucket(p))

    if roots:
        for r in roots:
            for p in _walk(os.path.expanduser(r), budget):
                add(p)
    else:
        home = Path(_HOME)
        terrs = [Path(os.path.expanduser(p[0]))
                 for p in scanrules.TERRITORIES.values()]
        for t in terrs:
            for single in (t / "settings.json", t / "settings.local.json",
                           t / "managed-settings.json", t / "mcp.json",
                           t / "CLAUDE.md"):
                add(single)
            for sub in ("hooks", "skills", "commands"):
                if (t / sub).is_dir():
                    for p in _walk(t / sub, budget):
                        add(p)
        add(home / ".claude.json")
        cwd = Path.cwd()
        for name in _INSTRUCTION_NAMES | {".mcp.json"}:
            add(cwd / name)
        add(cwd / ".github" / "copilot-instructions.md")
        for sub in (".claude", ".agents"):
            # cwd == $HOME (the patrol): cwd/.claude *is* a territory, already
            # covered by the passes above and below — walking it whole here
            # would spend the budget on file-history/ before any plugin root.
            if (cwd / sub).is_dir() and (cwd / sub) not in terrs:
                for p in _walk(cwd / sub, budget):
                    add(p)
        # Plugins (D10): depth measured from each plugin root (skills sit at
        # depth 8 from ~/.claude). Last pass so a plugin cache can starve
        # neither another agent's skills nor the project's own .claude/
        # control files (spec review 2026-09-18); roots inside junk dirs
        # skipped.
        for t in terrs:
            for root in _plugin_roots(t):
                if (root.is_dir() and not root.is_symlink()
                        and _SKIP_DIRS.isdisjoint(root.relative_to(t).parts)):
                    for p in _walk(root, budget):
                        add(p)
    return list(seen.values()), max(0, -budget[0])


# hook._SECRET has no left boundary (fine for tool payloads, an FP factory
# over prose: "task-completed"/"risk-based" contain "sk-…"). At rest we
# require a non-alnum left edge.
_SECRET_ALL = re.compile(
    r"(?<![A-Za-z0-9])(?:" + hook._SECRET.pattern + "|"
    + scanrules.SECRET_EXTRA.pattern + ")")


def _read(path):
    try:
        if path.stat().st_size > _MAX_FILE:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:512]:   # binary sniff (skill-detector discover.go)
        return None
    return raw.decode("utf-8", errors="replace")


def _evidence(line):
    return hook._clean(line.strip())[:_EVIDENCE_CAP]


def _fingerprint(rule_id, artifact, salt=""):
    """Novelty key. Deliberately coarser than the spec's draft
    (rule|artifact|line|evidence): line/evidence in the key means any edit
    to a flagged line re-pages a known finding, which the same spec's edge
    discipline forbids (skill-detector's delta.go uses soft keys for the
    same reason). Grain: one condition per (rule, artifact); drift salts
    with the content hash so each distinct state is one event."""
    return hashlib.sha256(
        f"{rule_id}|{artifact}|{salt}".encode()).hexdigest()


def _finding(scan_id, rule_id, category, severity, path, cls, agent,
             line_no, line, sha):
    art = _display(path)
    ev = _evidence(line)
    return {"v": 1, "ts": store.now(), "scan_id": scan_id,
            "rule_id": rule_id, "category": category, "severity": severity,
            "artifact": art, "artifact_class": cls, "agent": agent,
            "line": line_no, "evidence": ev, "sha256": sha,
            "fingerprint": _fingerprint(rule_id, art)}


# -- unattested-agent discovery (plan 011) ------------------------------------

_DISCOVER_MAX = 500   # candidate-dir cap; the sweep is cheap but bounded


def _discover_roots():
    """Roots whose top-level dirs are probed for un-dossiered agent homes.
    [scan] discover_roots = colon-separated paths; default = $HOME.
    Malformed config falls back to $HOME (never raises)."""
    import configparser
    home = os.path.expanduser("~")
    path = os.path.expanduser("~/.config/llmsnitch/config")
    cp = configparser.ConfigParser(inline_comment_prefixes=("#",))
    try:
        cp.read(path)
    except configparser.Error:
        return [home]
    raw = cp.get("scan", "discover_roots", fallback="~")
    roots = [os.path.expanduser(r.strip()) for r in raw.split(":") if r.strip()]
    return roots or [home]


def _dir_finding(scan_id, rule_id, category, severity, dirpath, signal):
    """_finding's sibling for a discovered directory: no line, no content
    hash, classify() has no class for it. Same dict shape — downstream
    (new-flag pass, routing, to_text) assumes these keys. agent stays the
    bare shared "unknown" bucket (plan 011 D1): per-dir grain lives in the
    fingerprint; a per-dir bucket would defeat notify-layer novelty and
    re-page every patrol."""
    art = _display(dirpath)
    return {"v": 1, "ts": store.now(), "scan_id": scan_id,
            "rule_id": rule_id, "category": category, "severity": severity,
            "artifact": art, "artifact_class": "agent_home",
            "agent": "unknown", "line": 0,
            "evidence": f"agent-home signal: {signal}", "sha256": "",
            "fingerprint": _fingerprint(rule_id, art)}


def discover_unattested(scan_id, trigger, roots=None):
    """Un-dossiered agent homes: top-level dirs under each discover-root
    that carry an agent-home signal (scanrules.DISCOVERY_*) and sit outside
    every known TERRITORY. Tier by context (plan 011 D2): patrol or a
    SYSTEM_TERRITORIES path → unattested_agent (high); manual non-system →
    scan_hygiene (low, record_only via routing). Routed as scan_finding, so
    quiet on cold start by design (D3): the first-ever scan ledgers, digests
    and trips the gate but does not banner. Depth-1, symlinks skipped,
    bounded. Never raises — a bad root is skipped."""
    home = os.path.expanduser("~")
    roots = roots if roots is not None else _discover_roots()
    sys_prefixes = [os.path.expanduser(p) for p in scanrules.SYSTEM_TERRITORIES]
    out, seen, budget = [], set(), _DISCOVER_MAX
    for root in roots:
        is_home = os.path.realpath(root) == os.path.realpath(home)
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for e in entries:
            if budget <= 0:
                return out
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            name = e.name
            if is_home and not name.startswith("."):
                continue                      # $HOME: dot-dirs only
            p = e.path
            if p in seen:
                continue
            seen.add(p)
            budget -= 1
            if _agent_bucket(p) != "unknown":
                continue                      # a known territory — skip
            sig = _home_signal(p)
            if not sig:
                continue
            in_system = any(p == sp or p.startswith(sp + os.sep)
                            for sp in sys_prefixes)
            tier = (("unattested_agent_home", scanrules.UNATTESTED_CATEGORY,
                     "high") if trigger == "patrol" or in_system
                    else ("unattested_agent_worktree", "scan_hygiene", "low"))
            out.append(_dir_finding(scan_id, *tier, p, sig))
    return out


def _home_signal(dirpath):
    """First agent-home signal directly inside dirpath, or None. Depth-1."""
    try:
        entries = list(os.scandir(dirpath))
    except OSError:
        return None
    for e in entries:
        try:
            if e.is_file(follow_symlinks=False) and \
                    e.name in scanrules.DISCOVERY_FILE_SIGNALS:
                return e.name
            if e.is_dir(follow_symlinks=False) and \
                    e.name in scanrules.DISCOVERY_DIR_SIGNALS:
                try:
                    if any(c.is_file(follow_symlinks=False) and
                           c.name.endswith(scanrules.DISCOVERY_SESSION_EXTS)
                           for c in os.scandir(e.path)):
                        return e.name + "/"
                except OSError:
                    continue
        except OSError:
            continue
    return None


def _frontmatter_allowed_tools(text):
    """Hand parser: 'allowed-tools:' value between the first two --- fences.
    Returns None when the key (or the opening fence) is absent. Bounded at
    400 lines / 32 KB of frontmatter — a resource cap, not an evasion
    window (plan 003)."""
    lines = text[:32768].splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:401]:
        if line.strip() == "---":
            return None
        if line.startswith("allowed-tools:"):
            return line.split(":", 1)[1].strip()
    return None


def scan_file(scan_id, path, cls, agent):
    text = _read(path)
    if text is None:
        return None, []
    sha = hashlib.sha256(text.encode()).hexdigest()
    findings = []
    body = text
    if text.startswith("﻿"):   # leading BOM is benign
        body = text[1:]
    for line_no, line in enumerate(body.splitlines(), 1):
        if len(line) > 4096:    # rules face attacker-sized lines; a real
            line = line[:4096]  # config line never approaches this
        canon = hook._canonical(line)
        for rid, cat, sev, classes, rx in scanrules.RULES:
            if cls in classes and (rx.search(line) or
                                   (canon is not line and rx.search(canon))):
                findings.append(_finding(scan_id, rid, cat, sev, path, cls,
                                         agent, line_no, line, sha))
        if _SECRET_ALL.search(canon if canon is not line else line):
            findings.append(_finding(scan_id, "secret_shape", "secret_at_rest",
                                     "high", path, cls, agent, line_no, line,
                                     sha))
    if cls == "skill_manifest":
        allowed = _frontmatter_allowed_tools(text)
        if allowed is not None and "Bash" not in allowed and \
                re.search(r"```(ba)?sh\b|subprocess|os\.system", text):
            findings.append(_finding(scan_id, "skill_undeclared_bash",
                                     "scan_hygiene", "low", path, cls, agent,
                                     0, "allowed-tools: " + allowed, sha))
    return sha, findings


# -- drift baseline ----------------------------------------------------------

def _baseline_path():
    return store.base_dir() / "baseline.json"


def _load_baseline():
    try:
        b = json.loads(_baseline_path().read_text())
        return b if isinstance(b, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_baseline(baseline):
    store._mkdir_private(store.base_dir())
    p = _baseline_path()
    with os.fdopen(store._open_private(p, os.O_WRONLY | os.O_TRUNC), "w") as f:
        f.write(json.dumps(baseline, indent=2))
    store._chmod_private(p)


def _cj_subset(doc):
    """~/.claude.json's semantic surface (quiet-patrol D09): mcpServers +
    projects[*].mcpServers; the rest is per-session churn."""
    return {"mcpServers": doc.get("mcpServers"),
            "projects": {k: v["mcpServers"]
                         for k, v in doc.get("projects", {}).items()
                         if isinstance(v, dict) and "mcpServers" in v}}


def _canon_sha(obj):
    return hashlib.sha256(json.dumps(
        obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _drift_salt(art, sha):
    """What the baseline tracks for an artifact: its content sha, except
    ~/.claude.json — Claude Code rewrites it every session (numStartups,
    tips, project history), so drift there is semantic: the sha of the
    canonical JSON of its _cj_subset. Unparseable JSON falls back to the
    whole-file sha."""
    if Path(art).name != ".claude.json":
        return sha
    try:
        subset = _cj_subset(json.loads(
            Path(os.path.expanduser(art)).read_text()))
    except Exception:   # noqa: BLE001 — malformed file: fall back, never raise
        return sha
    return _canon_sha(subset)


def _key_salts(art, cls):
    """{top-level key: sha of canonical value} for JSON control files —
    EVIDENCE only, never detection (T1104). ~/.claude.json salts its D09
    subset so its evidence keeps reading "mcpServers changed". None for
    other classes, non-dict docs, or any read/parse failure."""
    if cls not in ("claude_settings", "mcp_config"):
        return None
    try:
        doc = json.loads(Path(os.path.expanduser(art)).read_text())
        if Path(art).name == ".claude.json":
            doc = _cj_subset(doc)
        if not isinstance(doc, dict):
            return None
        # key NAMES are hostile input too: redact before they can reach
        # baseline.json or evidence (CLAUDE.md constraint 4)
        return {hook._clean(str(k)): _canon_sha(v) for k, v in doc.items()}
    except Exception:   # noqa: BLE001 — hostile file: evidence degrades
        return None


def _entry(art, cls, salt, first_seen):
    """A baseline entry: salt + first_seen, plus size and per-key salts
    recorded going forward (T1104; pre-upgrade entries lack them and the
    evidence just degrades — never crashes)."""
    e = {"sha256": salt, "first_seen_ts": first_seen}
    try:
        e["size"] = os.stat(os.path.expanduser(art)).st_size
    except OSError:
        pass
    keys = _key_salts(art, cls)
    if keys is not None:
        e["keys"] = keys
    return e


def _changed_evidence(prev, entry):
    """drift_changed evidence that names a decision (T1104): the changed
    top-level keys when both entries carry key salts, plus size delta and
    previous-sha prefix (for ~/.claude.json: the semantic salt, and the
    size delta is whole-file, churn included). Falls back to plain
    "changed"; redacted and capped like rule evidence, with the key list
    bounded so the mechanical tail survives the cap."""
    head = "changed"
    old_k, new_k = prev.get("keys"), entry.get("keys")
    if isinstance(old_k, dict) and isinstance(new_k, dict):
        diff = sorted(k for k in set(old_k) | set(new_k)
                      if old_k.get(k) != new_k.get(k))
        if len(diff) > 4:
            diff = diff[:4] + ["+%d more" % (len(diff) - 4)]
        if diff:
            head = ", ".join(k[:32] for k in diff) + " changed"
    mech = []
    if isinstance(prev.get("size"), int) and isinstance(entry.get("size"),
                                                        int):
        mech.append("%+dB" % (entry["size"] - prev["size"]))
    prev_sha = prev.get("sha256")
    if isinstance(prev_sha, str) and prev_sha:
        mech.append("was " + prev_sha[:8])
    if mech:
        head += " (" + ", ".join(mech) + ")"
    return hook._clean(head)[:_EVIDENCE_CAP]


def _cache_slot(art):
    """('<mkt>/<plug>', version, 'rest/path') for artifacts under a
    versioned plugin-cache root, else None."""
    parts = art.split("/")
    for i in range(len(parts) - 5):
        if parts[i] == "plugins" and parts[i + 1] == "cache":
            return ("/".join(parts[i + 2:i + 4]), parts[i + 4],
                    "/".join(parts[i + 5:]))
    return None


def _carry_forward(baseline, current):
    """T1101: a plugin version bump renames the walk root; the same
    (class, relative path, sha) under the new root is the same control
    surface, not drift. Pre-seed the new keys from any prior version
    (keeping first_seen_ts) so _drift stays silent for identical files
    and says changed — not added — for edited ones; then purge every
    baseline key of the superseded versions so they neither linger
    (scan stale-keep) nor tombstone as drift_removed."""
    cur_vers, base = {}, {}
    for key in current:
        slot = _cache_slot(key.split("\x1f", 1)[1])
        if slot:
            cur_vers.setdefault(slot[0], set()).add(slot[1])
    for key, entry in baseline.items():
        cls, art = key.split("\x1f", 1)
        slot = _cache_slot(art)
        if slot:
            base.setdefault(slot[0], {}).setdefault(slot[1], {})[
                (cls, slot[2])] = (key, entry)
    for plug, vers in cur_vers.items():
        old = {v: m for v, m in base.get(plug, {}).items() if v not in vers}
        if not old or not (vers - set(base.get(plug, {}))):
            continue        # nothing superseded, or no new root: no bump
        for key, (sha, cls, agent) in current.items():
            slot = _cache_slot(key.split("\x1f", 1)[1])
            if not slot or slot[0] != plug or key in baseline:
                continue
            match = [m[(cls, slot[2])] for m in base[plug].values()
                     if (cls, slot[2]) in m]   # any prior version, live too
            hit = next((e for _, e in match if e.get("sha256") == sha),
                       match[0][1] if match else None)
            if hit:
                baseline[key] = dict(hit)
        for m in old.values():
            for key, _ in m.values():
                baseline.pop(key, None)


def _drift(scan_id, baseline, current, rebaseline):
    """config_drift findings vs baseline; mutates baseline to current.
    First scan (empty baseline) and --rebaseline seed silently. Baseline
    entries hold the drift salt under "sha256" (see _drift_salt)."""
    findings = []
    seeded = not baseline
    now = store.now()
    if not seeded:
        _carry_forward(baseline, current)
    for key, (sha, cls, agent) in current.items():
        if cls == "hook_state":   # D08: runtime data, never fingerprinted
            continue
        prev = baseline.get(key)
        art = key.split("\x1f", 1)[1]
        salt = _drift_salt(art, sha)
        if prev is None:
            baseline[key] = _entry(art, cls, salt, now)
            if not seeded and not rebaseline:
                findings.append(_drift_finding(scan_id, art, cls, agent,
                                               "added", salt))
        elif prev.get("sha256") != salt:
            entry = _entry(art, cls, salt, prev.get("first_seen_ts", now))
            baseline[key] = entry
            if not rebaseline:
                findings.append(_drift_finding(
                    scan_id, art, cls, agent, "changed", salt,
                    _changed_evidence(prev, entry)))
    for key in list(baseline):
        if key in current:
            continue
        cls, art = key.split("\x1f", 1)
        p = Path(os.path.expanduser(art))
        if p.exists():
            if classify(p) == "hook_state":   # D08: a stale hook_script
                del baseline[key]              # entry, now state — no tombstone
            continue
        del baseline[key]
        if not rebaseline:
            # Attribute removals to the same territory add/change use —
            # a hard-coded "unknown" here splits one agent's drift
            # across two ledger buckets (visible in every digest).
            agent = _agent_bucket(os.path.expanduser(art))
            findings.append(_drift_finding(scan_id, art, cls,
                                           agent, "removed", ""))
    return findings


def _drift_finding(scan_id, art, cls, agent, change, sha, evidence=None):
    control = cls in scanrules.CONTROL_CLASSES
    cat = "config_drift" if control else "scan_hygiene"
    sev = "high" if control else "low"
    return {"v": 1, "ts": store.now(), "scan_id": scan_id,
            "rule_id": f"drift_{change}", "category": cat, "severity": sev,
            "artifact": art, "artifact_class": cls, "agent": agent,
            "line": 0, "evidence": evidence or change, "sha256": sha,
            "fingerprint": _fingerprint(f"drift_{change}", art, sha)}


# -- novelty diff vs previous scan (spec §2.5 edge discipline) ---------------

def _previous_fingerprints(reraised=None):
    """{fingerprint: artifact} still open after every stored scan, oldest
    first: a finding row opens, a tombstone closes. Folding the whole
    history is what lets an out-of-scope finding carry forward (D11) —
    a scan that neither re-emits nor tombstones it leaves it open.
    `reraised`, a set the caller passes in, is filled by the same fold with
    the fingerprints whose latest row was a re-raise (so a scan that skips
    the artifact cannot make a paged re-raise look new again).
    None when no scan has ever run."""
    scans = store.base_dir() / "scans"
    try:
        dirs = sorted(d for d in scans.iterdir() if d.is_dir())
    except OSError:
        return None
    if not dirs:
        return None
    fps = {}
    # ponytail: reads every scan dir each run; fine to thousands of daily
    # patrols, upgrade path is a rolling open-set file if it ever shows.
    for d in dirs:
        try:
            lines = (d / "findings.ndjson").read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            fp = row.get("fingerprint")
            if row.get("resolved"):
                fps.pop(fp, None)
            else:
                fps[fp] = row.get("artifact")
            if reraised is not None:
                if row.get("reraised") and not row.get("resolved"):
                    reraised.add(fp)
                else:
                    reraised.discard(fp)
    return fps


# -- waivers -----------------------------------------------------------------

def load_scan_waivers():
    """Well-formed config-audit rows only (D05: the file is shared with
    dep-audit, each loader filters its own shape). Malformed rows are
    ignored, never trusted to silence."""
    return [w for w in store.waivers_raw()
            if isinstance(w, dict) and w.get("surface") == "config-audit"
            and isinstance(w.get("rule_id"), str)
            and isinstance(w.get("artifact"), str)
            and isinstance(w.get("reason"), str) and w["reason"].strip()
            and isinstance(w.get("evidence"), list)
            and all(isinstance(e, str) for e in w["evidence"])]


def _apply_waivers(findings, waivers):
    """Verdict is per (waiver, artifact) match: equality match → D04 exact
    branch; glob match → subset branch. Exact-wins-per-match precedence;
    single flag per finding; drift rows never waivable (plan 018)."""
    # ponytail: O(waivers × findings) — fine at 8 waivers × ~40 findings.
    cur = {}
    for f in findings:
        rid, art = f.get("rule_id"), f.get("artifact")
        if rid and not rid.startswith("drift_") and art:
            cur.setdefault((rid, art), set()).add(f["evidence"])

    exact_verdicts = {}   # (rid, art) → bool
    glob_verdicts  = {}   # (rid, art) → list[bool]  (one per matching waiver)

    for w in waivers:
        w_rid, w_art = w["rule_id"], w["artifact"]
        snap_ev = set(w["evidence"])

        for (rid, art), cur_ev in cur.items():
            if rid != w_rid:
                continue
            if not _waiver_matches(w_art, art):
                continue
            if art == w_art:   # exact match: D04 equality
                verdict = (cur_ev == snap_ev)
                exact_verdicts[(rid, art)] = verdict
            else:              # glob match: subset rule
                verdict = cur_ev <= snap_ev
                glob_verdicts.setdefault((rid, art), []).append(verdict)

    # Exact-wins: assign from exact first, then glob (skipping already decided).
    decided = {}   # (rid, art) → "waived" | "reraised"
    for key, v in exact_verdicts.items():
        decided[key] = "waived" if v else "reraised"
    for key, verdicts in glob_verdicts.items():
        if key in decided:
            continue  # exact already decided
        decided[key] = "waived" if all(verdicts) else "reraised"

    for f in findings:
        key = (f.get("rule_id"), f.get("artifact"))
        if key in decided:
            f[decided[key]] = True


def add_scan_waiver(rule_id, artifact, reason, out):
    """Waive the pair as it stands in the latest stored scan — no rescan;
    the evidence set is snapshotted from those rows so the re-raise has a
    baseline. Replaces an earlier waiver for the same pair (re-waiving a
    re-raised finding re-snapshots it)."""
    if rule_id.startswith("drift_"):
        out.write("[ERROR] drift findings are not waivable — "
                  "rebaseline or revert\n")
        return 2
    loaded = _load_latest_scan()
    ev = sorted({f["evidence"] for f in (loaded[1] if loaded else [])
                 if f.get("rule_id") == rule_id
                 and _waiver_matches(artifact, f.get("artifact", ""))})
    if not ev:
        out.write(f"[ERROR] no finding {rule_id} x {artifact} in the latest "
                  "stored scan (artifact as `scan --report` prints it; "
                  "fnmatch globs allowed — quote them, `*` also crosses `/`)\n")
        return 2
    waivers = [w for w in store.waivers_raw()   # dep-audit rows ride along untouched
               if not (isinstance(w, dict) and w.get("surface") == "config-audit"
                       and (w.get("rule_id"), w.get("artifact")) == (rule_id, artifact))]
    waivers.append({"surface": "config-audit", "rule_id": rule_id,
                    "artifact": artifact, "reason": reason, "evidence": ev,
                    "waived_at": store.now()})
    p = store.waivers_path()
    with os.fdopen(store._open_private(p, os.O_WRONLY | os.O_TRUNC), "w") as fh:
        fh.write(json.dumps(waivers, indent=2))
    store._chmod_private(p)
    out.write(f"waived {rule_id} x {artifact} ({len(ev)} evidence)\n")
    return 0


# -- the scan ----------------------------------------------------------------

def run_scan(roots=None, rebaseline=False, trigger="manual"):
    scan_id = "scan-" + time.strftime("%Y%m%d-%H%M%S")
    d = store.base_dir() / "scans" / scan_id
    n = 1
    while d.exists():   # two scans in one second must not overwrite
        n += 1
        d = d.with_name(f"{scan_id}-{n}")
    scan_id = d.name
    started = store.now()
    targets, skipped = discover(roots)
    was_reraised = set()
    prev_fps = _previous_fingerprints(was_reraised)   # before this scan's dir exists

    findings, current, files_scanned = [], {}, 0
    for path, cls, agent in targets:
        sha, fnds = scan_file(scan_id, path, cls, agent)
        if sha is None:
            skipped += 1
            continue
        files_scanned += 1
        current[f"{cls}\x1f{_display(path)}"] = (sha, cls, agent)
        findings.extend(fnds)

    # Discovery sweeps its own [scan] discover_roots, not the target-scan
    # roots above — those mean "what to audit", these mean "where agents
    # might live" (plan 011 step 5).
    findings.extend(discover_unattested(scan_id, trigger))

    baseline = _load_baseline()
    findings.extend(_drift(scan_id, baseline, current, rebaseline))
    _save_baseline(baseline)

    cur_fps = set()
    for f in findings:
        f["new"] = prev_fps is None or f["fingerprint"] not in prev_fps
        cur_fps.add(f["fingerprint"])
    if prev_fps:
        # D11: a previous finding resolves only when its artifact was in
        # this run's scope — discovered (targets, so a size-skipped file
        # still counts) or gone from disk (the _drift removal test). An
        # out-of-scope artifact is neither re-emitted nor tombstoned.
        in_scope = {_display(p) for p, _, _ in targets}
        # unattested_agent_* artifacts are directories the sweep probed:
        # in scope when their parent is one of this run's discover roots.
        swept = {_display(Path(os.path.expanduser(r))) for r in _discover_roots()}
        for fp in sorted(prev_fps.keys() - cur_fps):
            art = prev_fps[fp]
            full = os.path.expanduser(art or "")
            if (art in in_scope
                    or (os.path.isdir(full) and os.path.dirname(art) in swept)
                    or not (art and os.path.exists(full))):
                findings.append({"v": 1, "ts": store.now(),
                                 "scan_id": scan_id, "fingerprint": fp,
                                 "resolved": True})

    _apply_waivers(findings, load_scan_waivers())
    for f in findings:   # a re-raise is new evidence (CONTEXT.md: Waiver)
        if f.get("reraised") and f["fingerprint"] not in was_reraised:
            f["new"] = True

    by_sev = {}
    for f in findings:
        if not f.get("resolved") and not f.get("waived"):
            by_sev[f["severity"]] = by_sev.get(f["severity"], 0) + 1
    meta = {"scan_id": scan_id, "started_at": started, "ended_at": store.now(),
            "roots": [str(r) for r in (roots or [])] or ["<territories+cwd>"],
            "files_scanned": files_scanned, "files_skipped": skipped,
            "findings_by_severity": by_sev, "trigger": trigger,
            "findings_waived": sum(1 for f in findings if f.get("waived")),
            "ruleset_sha256": scanrules.ruleset_sha256(),
            "build": llmsnitch.build_id()}

    store._mkdir_private(d)
    nd = d / "findings.ndjson"
    with os.fdopen(store._open_private(nd, os.O_WRONLY | os.O_TRUNC), "w") as fh:
        for f in findings:
            fh.write(json.dumps(f, separators=(",", ":")) + "\n")
    store._chmod_private(nd)
    meta["notify_routed"] = _route_to_notifier(findings)
    _write_meta(d / "meta.json", meta)
    return meta, findings


def _write_meta(mp, meta):
    with os.fdopen(store._open_private(mp, os.O_WRONLY | os.O_TRUNC), "w") as fh:
        fh.write(json.dumps(meta, indent=2))
    store._chmod_private(mp)


def _route_to_notifier(findings):
    """Route findings into the notify layer — config-audit is a second
    alert-producing surface, not a replacement for the scan report. Every
    finding becomes a notify ledger row; the (scan_finding, actor_bucket)
    novelty tuple means at most one banner per agent per window regardless
    of finding count — per-finding detail lives here and in `scan --report`.
    The notify tier is capped at the category default (quiet by design; a
    finding's own severity travels in the subject and the scan ledger).
    info/low findings carry no decision and are record_only (AGENTS.md
    doctrine) — except drift, which always names one (rebaseline or revert).
    Only a finding the scan marks NEW can banner: known findings are ledgered
    record_only (T1209) and stay in the digest and `scan --report`.
    Resolved tombstone rows are bookkeeping, not findings — no rule_id, not
    routed. Waived rows are ledgered record_only (D06). Returns False when
    the notify layer is unavailable, and the caller records that in meta so
    silence stays discoverable."""
    try:
        from fs_coil import notify as fs_notify
    except Exception:   # noqa: BLE001 — no vendored tree, or a broken one;
        return False    # the scan must survive either
    for f in findings:
        if f.get("resolved"):
            continue
        sev = f["severity"]
        # Only `critical` is load-bearing in the subject — `high` equals the
        # derived alert tier and would be redundant next to it.
        label = "critical " if sev == "critical" else ""
        fs_notify.notify(   # never raises (fail-closed by contract)
            "config-audit", "scan_finding",
            f"{label}{f['rule_id']}: {f['artifact']}",
            actor_bucket=f["agent"],
            record_only=bool(f.get("waived")) or not f.get("new") or (
                sev in ("info", "low")
                and not f["rule_id"].startswith("drift_")))
    return True


# -- emitters ----------------------------------------------------------------

def _drift_group(art):
    """Display-group label for a drift row under a plugin root, else None
    (T1103/D06: the decision is per plugin — trust this update? — not per
    file). Bare plugins/<name>/ layouts stay ungrouped (map fog)."""
    slot = _cache_slot(art)
    if slot:
        return "plugin %s %s" % slot[:2]
    parts = art.split("/")
    for i in range(len(parts) - 2):
        if parts[i] == "plugins" and parts[i + 1] == "marketplaces":
            return "marketplace " + parts[i + 2]
    return None


def _build_label(build):
    return f"build {build}" if build else "build not recorded"


def _partial_notes(meta, delivered):
    return ([f"notify layer unavailable — findings {delivered} here only"]
            if meta.get("notify_routed") is False else [])


def to_text(meta, findings):
    real = [f for f in findings if not f.get("resolved")]
    lines = [f"scan {meta['scan_id']}: {meta['files_scanned']} files, "
             f"{meta['files_skipped']} skipped, "
             f"{_build_label(meta.get('build'))}"]
    lines += [f"note: {n}" for n in _partial_notes(meta, "ledgered")]
    sev = meta["findings_by_severity"]
    if not real:
        lines.append("[OK] no findings")
    else:
        # Criticals first, then highs/mediums; counts close the block.
        # Drift under a plugin root rolls up to one line per root; the
        # per-file rows stay in findings.ndjson and --json (T1103).
        rows, groups = [], {}
        for f in sorted(real, key=lambda f:
                        -_SEVERITY_RANK.get(f["severity"], 0)):
            rank = _SEVERITY_RANK.get(f["severity"], 0)
            if rank < 2:
                continue
            g = (_drift_group(f["artifact"])
                 if f["rule_id"].startswith("drift_") else None)
            if g:
                d = groups.setdefault(g, {"rank": rank, "n": {},
                                          "new": False})
                d["rank"] = max(d["rank"], rank)
                d["new"] = d["new"] or bool(f.get("new"))
                k = (f["artifact_class"], f["rule_id"][6:])
                d["n"][k] = d["n"].get(k, 0) + 1
                continue
            mark = "NEW" if f.get("new") else "known"
            if f.get("waived"):
                mark += " waived"
            elif f.get("reraised"):
                mark += " RERAISED"
            rows.append((rank,
                         f"[{f['severity'].upper()}] {mark} {f['rule_id']} "
                         f"{f['artifact']}:{f['line']}  {f['evidence']}"))
        for g, d in sorted(groups.items()):
            sev_name = next(s for s, r in _SEVERITY_RANK.items()
                            if r == d["rank"])
            what = ", ".join("%d %s %s" % (n, cls, chg)
                             for (cls, chg), n in sorted(d["n"].items()))
            mark = "NEW" if d["new"] else "known"   # rollback re-adds: known
            rows.append((d["rank"],
                         f"[{sev_name.upper()}] {mark} drift: {g} — {what}"))
        rows.sort(key=lambda r: -r[0])
        lines += [line for _, line in rows]
        counts = [f"{k}={sev[k]}" for k in
                  sorted(sev, key=lambda s: -_SEVERITY_RANK.get(s, 0))]
        if meta.get("findings_waived"):
            counts.append(f"waived={meta['findings_waived']}")
        lines.append("findings: " + ", ".join(counts))
    resolved = sum(1 for f in findings if f.get("resolved"))
    if resolved:
        lines.append(f"resolved since last scan: {resolved}")
    # criticals only: the FP pain that motivated the hint was critical-tier
    # (2026-09-27 field report); highs are usually true positives.
    if any(not f.get("resolved") and not f.get("waived")
           and f["severity"] == "critical" for f in findings):
        lines.append("reviewed a finding? waive it: llmsnitch scan "
                     "--waive RULE_ID ARTIFACT --reason TEXT")
    return "\n".join(lines) + "\n"


def to_json(meta, findings):
    meta = dict(meta, partial=_partial_notes(meta, "ledgered"))
    return json.dumps({"meta": meta, "findings": findings}, indent=2) + "\n"


# -- CLI ---------------------------------------------------------------------

def _load_latest_scan():
    """(meta, findings) of the newest readable stored scan, or None.
    Read-only — tolerates a truncated findings tail like every other
    reader, and falls back past a corrupt/partial newest dir rather than
    claiming no scans exist."""
    scans = store.base_dir() / "scans"
    try:
        dirs = sorted((p for p in scans.iterdir() if p.is_dir()),
                      reverse=True)
    except OSError:
        return None
    for d in dirs:
        try:
            meta = json.loads((d / "meta.json").read_text())
            raw = (d / "findings.ndjson").read_text()
        except (OSError, json.JSONDecodeError):
            continue
        findings = []
        for line in raw.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                findings.append(row)
        return meta, findings
    return None


class _Parser(argparse.ArgumentParser):
    """Bad arguments must return the operational exit code (2), never
    SystemExit, and complain on `out` rather than stderr."""
    def error(self, message):
        raise ValueError(message)


def cmd_scan(argv, out):
    p = _Parser(prog="llmsnitch scan", add_help=False)
    p.add_argument("roots", nargs="*")
    p.add_argument("--format", dest="fmt", default="text",
                   choices=("text", "json"))
    p.add_argument("--fail-on", dest="fail_on", default="high",
                   choices=tuple(_SEVERITY_RANK))
    p.add_argument("--rebaseline", action="store_true")
    p.add_argument("--report", action="store_true")
    p.add_argument("--patrol", dest="patrol_run", action="store_true")
    p.add_argument("--waive", nargs=2, metavar=("RULE_ID", "ARTIFACT"))
    p.add_argument("--reason")
    try:
        a = p.parse_args(argv)
    except ValueError as e:
        out.write(f"[ERROR] {e}\n")
        return 2
    if a.waive:
        if not (a.reason or "").strip() or a.roots or a.report or a.rebaseline:
            out.write("[ERROR] --waive RULE_ID ARTIFACT --reason TEXT "
                      "(reads the stored scan — no ROOT/--report/--rebaseline)\n")
            return 2
        return add_scan_waiver(a.waive[0], a.waive[1], a.reason, out)
    for r in a.roots:
        if not Path(os.path.expanduser(r)).exists():
            out.write(f"[ERROR] no such root: {r}\n")
            return 2

    if a.report:
        if a.roots or a.rebaseline:
            out.write("[ERROR] --report reads the stored scan — "
                      "drop ROOT/--rebaseline\n")
            return 2
        loaded = _load_latest_scan()
        if loaded is None:
            out.write("[ERROR] no stored scans — run `llmsnitch scan` first\n")
            return 2
        meta, findings = loaded
    else:
        meta, findings = run_scan(a.roots or None, a.rebaseline,
                                  "patrol" if a.patrol_run else "manual")
    out.write({"text": to_text, "json": to_json}[a.fmt](meta, findings))

    threshold = _SEVERITY_RANK[a.fail_on]
    breach = any(not f.get("resolved") and not f.get("waived")
                 and _SEVERITY_RANK.get(f["severity"], 0) >= threshold
                 for f in findings)
    rc = 1 if breach else 0
    passes = {"scan": rc}
    if a.patrol_run:
        # The daily patrol carries scan, dep-audit, the hook witness, house
        # rules and check in one process (T508). Worst verdict wins; a breach
        # (1) in any surface is never masked by an operational failure (2)
        # in another.
        from . import bulletin, depaudit, gate, rules, witness
        if bulletin.needs_refresh():
            bulletin.refresh(out)   # failure warns; the audit runs on the old cache
        dep_rc = depaudit.cmd_depaudit(["--format", a.fmt], out)
        w_rc = witness.patrol(out)
        r_rc = rules.patrol(out)
        c_rc = gate.patrol(out)
        passes.update(depaudit=dep_rc, witness=w_rc, rules=r_rc, check=c_rc)
        rcs = (rc, dep_rc, w_rc, r_rc, c_rc)
        rc = 1 if 1 in rcs else max(rcs)
        meta["patrol"] = {"passes": passes, "exit": rc}
        if not a.report:   # a stored scan is read, never rewritten
            _write_meta(store.base_dir() / "scans" / meta["scan_id"]
                        / "meta.json", meta)
        if a.fmt == "text":
            out.write(f"patrol: build {llmsnitch.build_id()}, "
                      + " ".join(f"{k}={v}" for k, v in passes.items())
                      + f", exit {rc}\n")
    return rc
