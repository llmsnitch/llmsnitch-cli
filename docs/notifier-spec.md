# Notifier Redesign Spec

**Status**: accepted — this is the wayfinder map's destination artifact
(`.wayfinder/map.md`, decisions D01–D27). Every design choice below cites the
map decision it derives from. The audience is a fresh Claude Code session
executing the migration; nothing here assumes conversation context.

**Read first**: `AGENTS.md` (the actionability doctrine) and `README.md`
(design constraints: stdlib-only, `dependencies = []`, no network code, flat
files, hot path never blocks). Both are non-negotiable and test-enforced.

## Context

llmsnitch currently ships three unrelated notification mechanisms (D01, D24):

1. **`fs_coil/notifier.py`** — a 60-second in-memory dedup dict
   (`Notifier._should_emit`). Forgets everything on daemon restart; pages the
   same known-benign event forever.
2. **`fs_coil/bridge.py:edge_alert`** — edge-triggered verdict transitions
   for the session-shed / agent-flick wrappers, persisted per-tool in
   `state.json`.
3. **`fs_coil/monitor.py:_low_noise`** — a hardcoded suppression for
   Anthropic-signed processes reading `~/Library/Keychains/`, plus the T001
   stopgap (`[notify] suppress_*` globs in `light_watcher.py`, kept as an
   interim relief valve per D03 and deleted by this migration's final
   ticket).

The doctrine in `AGENTS.md` says every alert must pass three gates —
**Decision** (names an action), **Actor** (names who did it), **Novelty**
(recurring known-benign patterns roll into a digest, never page one at a
time). The grounding failure (2026-08-18): five pages in one day for Claude
Code's own plugin installer, zero pages for the `az` CLI reading a keychain
PAT. This spec replaces all three mechanisms with one notify layer that
enforces the three gates universally across every alert surface (D04).

**Source-of-truth note for the executor**: the original fs-coil source repo
was trashed; the only current code (including the T001 stopgap) is the
root-owned installed tree at `/usr/local/share/llmsnitch/fs_coil/` and the
wrapper scripts `/usr/local/bin/{fs-coil,session-shed,agent-flick}`.
Migration ticket T003 vendors that tree into this repo (user decision,
2026-08-19). Until T003 lands, treat `/usr/local` as read-only reference.

### Declared deviations from the map

Where this spec knowingly diverges from a map decision's literal text, the
divergence is registered here (body sections may restate the reasoning in
place where the executor needs it; this list is the complete index):

- **D08** `events.ndjson` → daily `events-YYYY-MM-DD.ndjson` files. D11's
  "daily rotation matching fs-coil's existing pattern" *is* date-stamped
  files; a single growing file would need a real rotator.
- **D11** "rotation via LaunchAgent" → no rotation agent exists. The
  per-event date-stamped filename rotates implicitly; retention stays with
  `fs-coil prune --target notify`, which D11 itself specifies.
- **D14** "first-match wins: path, exe, signing" → process signals
  (signing, then exe) always outrank path, and path is consulted only when
  no process signals exist. Under the literal order, any binary writing
  into `~/.claude` in deep mode would attribute to Claude and D07's
  actor-mismatch could never fire.
- **D17** registry schema gains an optional `cache_paths[]` — D06's
  `agent_plugin_cache` category is unclassifiable without it.
- **D20** "`[agents]` section" → an `[agent.<name>]` section family. INI
  has no nested structure; one section per agent is the closest faithful
  encoding.
- **D23** "deny-list rules tagged `severity=critical`" → tagging is by
  deny-pattern string, via `CRITICAL_DENY_PATTERNS` in code plus
  `[notify] critical_patterns` in config (see severity derivation).
- **Additions with no map decision behind them** (from review, not
  grilling): severity is derived rather than caller-passed; startup
  "armed" banners are deleted (AGENTS.md exempts nothing); recovery
  transitions are ledger-only (`record_only`) because a recovery names no
  decision; T005 — not the final ticket — deletes the stopgap's watcher
  helpers, because they die atomically with their call sites (T007's grep
  re-verifies the stopgap is fully gone).

## Scope

In scope — all llmsnitch alert surfaces (D02):

| Surface id | What it is | Runs as |
|---|---|---|
| `fs-coil-light` | fswatch/FSEvents watcher (writes only, no FDA) | user LaunchAgent `com.slav-it.fs-coil` |
| `fs-coil-deep` | eslogger watcher (reads + writes + execs, needs FDA) | root LaunchDaemon `com.slav-it.llmsnitch` |
| `config-audit` | `llmsnitch scan` — cold-path config audit over agent artifacts | user, on demand |
| `session-check` | the Patrol's `check` pass — fail-rate/health gate over sessions that ended since the previous Patrol | daily Patrol (`llmsnitch scan --patrol`) |
| *(future)* | any new watcher (e.g. proc-eye) calls the same API | — |

> **Retired surfaces (2026-08-27, `.wayfinder/rd-triage/map.md`)**: the
> `session-shed` (agenttrace health-gate wrapper) and `agent-flick`
> (agent-strace cost-gate wrapper) surfaces were cleared from the repo —
> their wrapped upstream binaries are not installed and llmsnitch is the
> reimplementation. Live copies at `/usr/local/bin/` are inherited by
> track B. `threshold_breach` remains reserved for a live, edge-triggered
> gate emitter; the Patrol's after-the-fact `check` pass uses
> `check_breach` (plan 020).

Config groups `fs-coil-light` and `fs-coil-deep` under one policy section
`[notify.fs-coil]`; the ledger keeps them distinct in the `surface` field.

Out of scope: see [§ Out of scope](#out-of-scope) at the end (copied from the
map).

## Domain model

Canonical vocabulary — also recorded in the repo-root `CONTEXT.md`. Use these
words exactly; the code, config, ledger, and docs all share them.

- **Surface** — an alert-producing subsystem (table above). Stored per
  ledger row.
- **Category** — code-defined enum classifying what happened (D05, D06).
  The unit of policy: novelty windows and config overrides key off it.
- **Actor bucket** — normalized short name for who did it (`claude-code`,
  `bash`, `unknown`, …). Drives novelty math (D16).
- **Actor raw** — verbatim executable path, recorded for forensics only
  (D16). Never used in novelty math.
- **Novelty tuple** — the pair `(category, actor_bucket)`. The key the
  novelty gate deduplicates on (D12, D13).
- **Novelty window** — per-tuple duration during which repeats of the same
  tuple are suppressed (logged, not paged). Defaults live in the category
  enum; config can override per category and per tuple (D06, D13).
- **Cold trail** — the persistent NDJSON event ledger. Every event the
  notify layer successfully processes lands here, paged or not; a failing
  call leaves the degraded flag as its trace instead (D08, D21).
- **Hot state** — the small JSON novelty index consulted on the hot path
  (D12). Different rhythm from the ledger, so a different file.
- **Degraded flag** — persistent marker set when the notify layer itself
  fails; surfaced by `fs-coil status` and the dashboard, never by push (D22).
- **Cold start** — the 24h learning window after install during which
  everything is ledgered but only `critical` severity pages (D23).
- **Edge-triggered** — fires only on a verdict *transition*
  (pass→breach, breach→pass), never on a repeated state (D06:
  `threshold_breach`).
- **Actor mismatch** — a registered agent touching a *different* registered
  agent's directory; a metadata flag on `deny_write`, not a category (D07).
- **Agent registry** — the table of known agents and their identifying
  signals: paths, exe basenames, signing ids (D17).
- **Outlet** — a consumption path a decided notification reaches the user
  through: Notification Center, `fs-coil noise`, the daily digest, the TUI
  badge (D18 calls these "delivery surfaces"; renamed because *Surface* is
  reserved for producers).

## Architecture

New code lives in two files inside the vendored `fs_coil` package:

- `fs_coil/notify.py` — category enum, ledger writer, hot-state store,
  novelty gate, cold-start logic, degraded flag, duration parser, and the
  public `notify()` entry point.
- `fs_coil/agent_registry.py` — built-in registry of 7 agents, config-merge
  logic, and `attribute_actor()`.

Everything is Python 3.9+ stdlib. No new dependencies, no network, no
daemon: the notify layer is a library the existing watchers call in-process.

### The `notify()` API

```python
def notify(surface, category, subject, *,
           actor_bucket=None,     # from attribute_actor(); "unknown" if None
           actor_raw=None,        # verbatim exe path if known
           pinfo=None,            # deep-mode process dict (pid, exe, sign, …)
           deny_pattern=None,     # matched deny rule — REQUIRED for deny_*,
                                  # agent_* and keychain_access events
           actor_mismatch=None,   # from classify_event(); target agent (D07)
           record_only=False,     # ledger row only, no outlet delivery — for
                                  # events that carry no decision (recovery)
           title=None, message=None,   # NC rendering; built from fields if None
           icon_actor=None, exe_path=None, rexe_path=None,  # icon passthrough
           ) -> bool:
    """Single entry point for every alert surface. Returns True iff a
    Notification Center banner was actually posted (a DELIVERY verdict —
    with outlet_nc or enabled off it is always False even for events that
    pass every gate). NEVER raises (D21)."""
```

There is no `severity` parameter — severity is **derived, never passed**:
`"critical"` if `actor_mismatch` is set OR `deny_pattern` is a tagged
critical rule, else the category's default from the enum table. One
computation, one place, no precedence question. Critical-rule tagging
implements D23's "deny-list rules tagged `severity=critical`": a
`CRITICAL_DENY_PATTERNS` frozenset in `fs_coil/deny_rules.py` (ships empty
— tagging a rule critical pierces cold start, so defaults must be
conservative) unioned with the `[notify] critical_patterns` comma-separated
list. Both are **deny-pattern strings compared by exact equality** against
the `deny_pattern` value — no fnmatch, no path matching. Equality is
well-defined because `match_deny` returns the rule pattern verbatim in its
unexpanded tilde form (`"~/.ssh/**"`), and that same string lands in the
row's `deny_pattern` field. This is how a user makes a specific watched
path page even during the learning window.

**Event sources**: `notify()` is only ever called for events that already
cleared a surface-level trigger — a deny-list match (`match_deny`) in the
watchers, a keychain-classified exec in deep mode, or (retired surfaces)
an `edge_alert` verdict transition. The notify layer never scans paths
itself; the deny-list matcher stays the event source (out of scope to
rewrite). `classify_event` then *refines* a watcher event by territory —
which is why `deny_pattern` is required for every watcher-originated event
even when the final category is `agent_self`.

**Decision chain (normative)** — the exact order for one event; every step
names its inputs and outputs. Ticket done criteria are defined against this
chain:

| # | Step | In | Out |
|---|---|---|---|
| 1 | `attribute_actor` | `pinfo` / `ppid` / path | `actor_bucket`, `actor_raw` |
| 2 | `classify_event` (watcher events; edge-triggered gate callers pass `threshold_breach` directly, deep-mode keychain/self-read callers pass their category directly) | path, mode, `actor_bucket` | `category`, `actor_mismatch` |
| 3 | severity derivation | `category`, `actor_mismatch`, `deny_pattern` vs critical-rule tags | `severity` |
| 4 | novelty gate — under the hot-state lock, resolve the tuple: `first_seen` (never seen → page), `window_expired` (last page older than window → page), `window_repeat` (inside window → suppress, count++), `edge` (`threshold_breach` only — its window is 0, so every call pages; the "certification" that this is a real transition is structural: `edge_alert` only invokes its callbacks on transitions, so no parameter is needed) | tuple, hot state, now | preliminary `novelty_reason`, `notified` |
| 5 | cold-start override — if `now < install_ts + cold_start` and severity ≠ `critical`: force `novelty_reason=cold_start_suppressed`. **Precedence: cold start beats `edge`** — a first-day cost breach lands in ledger + digest, not NC (D23 is categorical; only `critical` pierces it). `last_notified_ts` is NOT updated for a cold-start-suppressed event | step-4 result, `install_ts` | final `novelty_reason` |
| 6 | delivery decision + ledger append — `notified` = gate passed (steps 4–5 say page) AND not `record_only` AND `[notify] enabled` AND `outlet_nc` AND the surface's section enabled. **`notified` means "a banner was posted", nothing else** — gate outcome lives in `novelty_reason`, so a ledger-only row reads `novelty_reason=first_seen, notified=false`. Then append exactly one row per non-failing `notify()` call carrying the final outcomes (the fail-closed path below is the sole exception, and it leaves the degraded flag as its trace) | steps 1–5 outputs, `record_only`, config | final `notified`, one NDJSON row |
| 7 | post — iff `notified`: deliver via the existing `Notifier` NC mechanics (terminal-notifier, unique `-group` per banner, `launchctl asuser` when euid is 0), constructing a **fresh `Notifier` per call** — its legacy in-memory cooldown is per-instance and empty on construction, so it cannot interfere before T005 deletes it (D24; the novelty gate is the replacement) | row | banner; the return value |

The **degraded flag never suppresses** — while set, every `notify()` call
still attempts the full chain (that is exactly how the flag clears on the
next full success). There is deliberately no `degraded_suppressed`
`novelty_reason`. Flag writes (set and clear) happen inside the same lock
acquisition as the step-4/6 hot-state access — never a second lock.
`record_only` semantics, precisely: it suppresses the NC banner ONLY. The
row still ledgers and therefore still reaches `fs-coil noise`, the digest,
and the TUI badge (they all read the ledger). A `record_only` call
increments `count_in_window` but never updates `last_notified_ts` — it
must not burn the tuple's page slot (moot for `threshold_breach`, whose
window is 0, but load-bearing for any future `record_only` use on a
windowed category).

**Fail-closed** (D21, D22): the entire chain runs inside one
`try/except Exception`. On any error: no banner, no ledger row (D21 is
explicit: suppress everything), and best-effort — append
`NOTIFIER-ERROR: <reason>` to the daily fs-coil log (the existing `Logger`,
i.e. `~/Library/Logs/llmsnitch/fs-coil/fs-coil-YYYY-MM-DD.log`) and set
`degraded = "<reason>"` + `degraded_ts` in hot state. `notify()` returns
False. Yes, this means a permission failure loses that event's row — the
accepted D21 trade; the NOTIFIER-ERROR line and the degraded flag are the
trace it leaves. Clearing rule: an error-reason flag is cleared by the next
fully-successful `notify()` call or by `degraded_flag_ttl` expiry (default
24h) — whichever first. The one exception is `state_reset` (set by
hot-state recovery, below): it records a past *event*, not an ongoing
condition, so successful calls do NOT clear it — only TTL expiry does;
otherwise the very call that performed the reset would erase its own
evidence. Broken notifier is discoverable via `fs-coil status` and the
dashboard badge, never assumed from silence.

Startup "armed" banners (`fs-coil armed`, `fs-coil (light) armed`) are
**deleted in T005** — `AGENTS.md` exempts nothing from the actionability
test, and an armed banner names no decision. Liveness is a pull concern:
the startup log line remains, and `fs-coil status` / the dashboard show
daemon state.

### Category enum (D06, D07)

`fs_coil/notify.py` defines exactly these at launch. Categories are code, not
config (D05): config selects and tunes, it never invents categories.

| Category | Fires when | Default window | Default severity | Action the page names |
|---|---|---|---|---|
| `agent_self` | An agent writes inside its *own* registered dirs (e.g. Claude Code → `~/.claude/settings.json`) | 24h | low | none — digest only; recall via `fs-coil noise` |
| `agent_plugin_cache` | An agent writes its own plugin/cache dirs (`~/.claude/plugins/cache`, …) | 24h | low | none — digest only |
| `agent_signed_self_read` | Deep mode: an OS-verified agent-signed process reads `~/Library/Keychains/` (absorbs `_low_noise`, D25) | 24h | low | none — digest only; audit trail intact |
| `deny_write` | Write to a watched sensitive path by an unrecognized actor — or by a registered agent into *another* agent's dirs (`actor_mismatch` set, severity `critical`) | 1h | high | investigate the writing process; revoke/kill if unexpected |
| `deny_read` | Deep mode: read of a watched path by an unrecognized actor | 5m | high | investigate; rotate the credential if unexpected |
| `keychain_access` | Deep mode: `security find-generic-password` etc. by a watched process (except when `agent_signed_self_read` matches — predicate `is_signed_self_read(pinfo, path)`, which lives in `fs_coil/agent_registry.py`; `monitor.py` calls it and passes the resulting category) | 5m | high | check which item was read; rotate if unexpected |
| `threshold_breach` | gate verdict transition (reserved — original wrapper emitters retired 2026-08-27) | edge-triggered (0) | high | review the session; kill the runaway session |
| `scan_finding` | `llmsnitch scan` finding routed by the config-audit surface. **Quiet by design**: the notify tier is capped at `high` and never pierces cold start — a critical finding is labeled in the subject (`critical <rule_id>: <path>`; other severities carry no label, the alert tier already says `high`), and every finding's full severity lives in the scan's own ledger; `scan --report` is the loud, complete view. info/low findings are `record_only` (no decision) except `drift_*`, which always names one (rebaseline or revert). Only a finding the scan marks NEW (fingerprint not open in any stored scan, or the first scan that re-raises a Waiver) can banner; known findings are `record_only` and stay in the digest and `scan --report` (plan 020). | 24h | high | review the findings: `llmsnitch scan --report` |
| `check_breach` | The Patrol's check pass finds a session that ended since the previous Patrol over `max_tool_fail_rate` or under `health_floor`. Once per session (state in `check-state.json`); actor bucket `<harness>:<sid8>`; the subject carries only the session prefix, reasons, counts and cwd, never tool input (plan 020). | 24h | high | review the session's failed calls: `llmsnitch show <session>` |
| `unattested_agent` | The scan finds an un-dossiered agent home: a directory with an agent-home signal (`scanrules.DISCOVERY_*`) outside every registered territory (plan 011). Scan-side category — it routes through `scan_finding` and so is **quiet on cold start**: the first-ever scan lands in ledger + digest + exit code only; the next patrol banners it. | 24h | high | attest or remove — add `.dossiers/<name>.md` to bring it under coverage if you installed it; otherwise remove the directory and rotate any credential it could read |

Windows are expressed as duration strings: integer + `s`/`m`/`h`/`d`.
Parser lives in `notify.py` (`parse_window("24h") → 86400`). The meaning of
`0` depends on the knob: for a category *window* it means edge-triggered;
for `cold_start` and `degraded_flag_ttl` it means disabled (no learning
window / flag never auto-expires). **`edge` is defined by the resolved
window, not by category name**: `novelty_reason=edge` whenever a tuple's
window resolves to 0 — by default only `threshold_breach`'s does, but a
user override changes behavior honestly (`window_threshold_breach = 24h`
turns breach paging into ordinary windowing, and T006's `edge` criterion
assumes the default; `window_deny_write = 0` makes every deny_write page,
reason `edge`). Test recipes below use `cold_start = 0` to sidestep the
learning window.

`agent_signed_self_read` preserves `_low_noise`'s security property (D25):
the *suppressing* predicate trusts only OS-verified signals — the signing id
from the registry (`rsign`/`sign` prefix match), falling back to the genuine
app-bundle executable layout (`/<App>.app/contents/macos/` substring), never
a bare attacker-nameable directory. See `_low_noise` in the vendored
`fs_coil/monitor.py` for the exact semantics being ported.

### Agent registry (D17)

`fs_coil/agent_registry.py` ships this built-in table; `[agent.<name>]`
config sections add new agents or extend an existing agent's lists — no code
change to register an agent.

```python
AGENTS = {
    "claude-code": {
        "paths": ["~/.claude", "~/.claude.json"],   # dirs by prefix, files by equality
        "cache_paths": ["~/.claude/plugins/cache"], # agent_plugin_cache territory
        "exes": ["claude", "Claude"],
        "signing_ids": ["com.anthropic."],   # prefix match
    },
    "codex":    {"paths": ["~/.codex"],      "exes": ["codex"],    "signing_ids": []},
    "aider":    {"paths": ["~/.aider"],      "exes": ["aider"],    "signing_ids": []},
    "copilot":  {"paths": ["~/.copilot"],    "exes": ["copilot", "github-copilot"], "signing_ids": []},
    "cursor":   {"paths": ["~/.cursor"],     "exes": ["cursor", "Cursor"],   "signing_ids": []},
    "windsurf": {"paths": ["~/.windsurf"],   "exes": ["windsurf", "Windsurf"], "signing_ids": []},
    "agy":      {"paths": ["~/.agy"],        "exes": ["agy"],      "signing_ids": []},
}
```

Signing ids for the six non-Claude agents ship empty — real values must be
observed, not guessed (see [§ Open questions](#open-questions)). Discover
with `codesign -dr - /Applications/<App>.app` and add via config.
`cache_paths` is optional per agent (only claude-code ships one); for other
agents `agent_plugin_cache` cannot fire until a `cache_paths` is configured
— by design, not omission.

**`attribute_actor(path=None, pinfo=None, ppid=None) → (bucket, raw)`** —
D14's three signals, resolved into two branches. (This deliberately refines
D14's "first-match-wins, path first" listing: path must NOT be consulted
when process signals exist, or an unrecognized binary writing into
`~/.claude` in deep mode would be attributed to Claude and suppressed — and
D07's actor-mismatch could never fire. The map's intent, made safe.)

- **Process signals available** (`pinfo` from deep mode, or `ppid` from a
  future watcher via best-effort `ps -p <ppid> -o comm=`, races accepted,
  D15): check in order — (1) `pinfo["rsign"]`/`pinfo["sign"]` prefix-matches
  a registered agent's `signing_ids` (OS-verified, unspoofable — checked
  first); (2) basename of `pinfo["rexe"]`/`pinfo["exe"]` matches an agent's
  `exes`; (3) otherwise normalize known tool basenames (`bash`, `git`,
  `python`, `security`, …) to their own buckets, else `unknown`. Path is
  never consulted on this branch.
- **No process signals** (fs-coil light: FSEvents/fswatch events carry no
  pid at all — there is nothing to `ps`): the touched path is the *only*
  signal. Path inside a registered agent's `paths` → that agent (D14 signal
  3); else `unknown`. **Named ceiling**: light mode attributes territory,
  not actors — it cannot distinguish Claude writing `~/.claude/settings.json`
  from an intruder doing the same. That is the same blindness the T001
  stopgap had, and the standing reason deep mode exists.

Digest rollups use the reserved bucket `aggregate` (D16). "Inside" is
exact-segment prefix: `path == p or path.startswith(p + "/")` after `~`
expansion; single-file registry entries (`~/.claude.json`) match by
equality only.

**`classify_event(path, mode, actor_bucket) → (category, actor_mismatch)`**
— watcher callers do not pick categories by hand; this registry helper does.
It is called in BOTH light and deep mode, always on an event that already
matched the deny list. (Deep-mode `keychain_access` and
`agent_signed_self_read` are the two caller-determined exceptions, decided
from the exec/signing context before this helper would run.) Let Y = the
registered agent whose `paths` contain `path` (None if no agent's do):

| Case | Category | `actor_mismatch` |
|---|---|---|
| Y is None | `deny_write` / `deny_read` by mode | — |
| `actor_bucket == Y` | `agent_plugin_cache` if inside Y's `cache_paths`, else `agent_self` | — |
| `actor_bucket` is a registered agent X ≠ Y | `deny_write` (severity becomes `critical` via the derivation rule, D07) | `"<Y>"` |
| `actor_bucket` is any other bucket (`bash`, `unknown`, …) | `deny_write` / `deny_read` by mode | — |

Rows are evaluated top-down (row 1 catches Y = None regardless of bucket;
rows 2–4 assume Y is set). Light-mode note: because light attribution is
path-only, a light event lands in row 1 (outside any agent's territory,
bucket `unknown` — e.g. a write to `~/.ssh/config`) or row 2 (inside an
agent's territory, where path attribution already set bucket = Y). Rows 3
and 4 — an identified *other* process inside agent territory — are
deep-mode-only in practice. One table, no mode switch.

**Actor-mismatch rule** (D07): critical severity bypasses cold-start
suppression (D23) but still respects the novelty window (one page per tuple
per hour, not one per write).

### Event ledger — the cold trail (D08–D11)

- **Location**: `~/Library/Logs/llmsnitch/notify/events-YYYY-MM-DD.ndjson`
  — one file per day. (D08 named `events.ndjson`; D11's daily rotation
  "matching fs-coil's existing pattern" resolves it to date-stamped daily
  files, exactly like `fs-coil-YYYY-MM-DD.log`. The filename is computed per
  event, so a date roll mid-run needs no rotation daemon.)
- **Permissions**: files `0600`, directory `0700` (matches llmsnitch policy).
- **Write mechanics** (D10): one `json.dumps(...) + "\n"` per event, one
  `os.write()` call on an `O_APPEND` fd. On a local filesystem the kernel
  serializes O_APPEND writes, so concurrent writers (root daemon + user
  agent + wrappers) never interleave mid-row — provided each row is a
  single small write. Enforce: truncate `actor_raw`/`subject` to 500 chars
  and drop `pinfo` if the encoded row would exceed 3500 bytes — after those
  two steps the remaining fields are all short fixed-vocabulary values, so
  the row is structurally under the cap; no further rule is needed.
  (PIPE_BUF governs pipes, not regular files — the single-write discipline
  is the actual guarantee here.)
- **Ownership**: fs-coil deep runs as root, and root must never leave
  root-owned files under the user's home — the user-side agent, wrappers,
  and CLI could then neither append nor read. Any notify-layer file or
  directory created while `euid == 0` is `chown`'d to the console user
  immediately after creation, exactly the `Notifier._chown_user` pattern
  (with `follow_symlinks=False`) already used for icon caches. This applies
  to the ledger dir, daily ledger files, digest files, the
  `~/Library/Caches/llmsnitch/` dir, `notify-state.json`, and
  `notify-state.lock`. The console user and home resolve via the existing
  `fs_coil.runtime.console_user()` / `user_home()` — the same resolution
  `Logger` uses; if there is no console user (boot, nobody logged in), the
  same fallback applies (`os.path.expanduser("~")`), matching current
  fs-coil behavior. A failed chown is a notify-layer error like any other:
  degraded flag + NOTIFIER-ERROR line, never silently swallowed.
- **Retention** (D11): `fs-coil prune --target notify [--days N]` deletes
  ledger and digest files older than N days (default 45 — phase 2's
  content-based digest needs a full 30 days of history plus headroom; 30
  exactly would be borderline), same date-stamp parsing as the existing
  log prune. `fs-coil prune` without `--target`
  keeps its current meaning (fs-coil logs); `--target logs` names that
  explicitly. No other targets.

**Row schema** (D09) — fixed key order, epoch-seconds floats
(`time.time()`), optional keys omitted when empty:

```json
{"v": 1,
 "ts": 1755640000.123,
 "surface": "fs-coil-light",
 "category": "deny_write",
 "actor_bucket": "unknown",
 "actor_raw": "/usr/local/bin/mystery",
 "subject": "~/.ssh/config",
 "severity": "high",
 "first_seen_ts": 1755639000.0,
 "count_in_window": 3,
 "novelty_reason": "window_repeat",
 "notified": false,
 "deny_pattern": "~/.ssh/**",
 "pinfo": {"pid": 123, "ppid": 45, "exe": "...", "sign": "...", "rexe": "...", "rsign": "..."},
 "actor_mismatch": "codex",
 "record_only": true}
```

`record_only` (optional, omitted when false) marks rows written by
`record_only=True` calls — it is what lets the digest and `fs-coil noise`
tell a recovery from a suppressed breach. Window bookkeeping:
`window_expired` resets `count_in_window` to 1 and `first_seen_ts` to now —
both fields describe the *current* window, not all time (`fs-coil noise`
and the digest display them; phase 2 ignores them).

`subject` is the tilde-shortened path (or, for `threshold_breach`, the
verdict summary like `"health 40 < 70"`). `novelty_reason` enum:
`first_seen | window_expired | window_repeat | edge | cold_start_suppressed`
— exactly the outcomes of decision-chain steps 4–5, nothing else. No secret
*values* ever land in a row — paths and credential types only (same rule as
the rest of llmsnitch).

### Hot state — the novelty index (D12, D13)

- **Location**: `~/Library/Caches/llmsnitch/notify-state.json` (create the
  directory `0700` on first use; nothing else lives there yet).
  `notify-state.json`, its `.tmp` and `.bak` siblings, and
  `notify-state.lock` are all `0600` (README's flat-file policy).
- **Schema** (versioned; unknown `version` → move the hot state aside to
  `notify-state.json.bak` and start fresh — a novelty reset is fail-safe
  because the ledger is untouched):

```json
{"version": 1,
 "install_ts": 1755600000.0,
 "degraded": null,
 "degraded_ts": null,
 "tuples": {
   "deny_write|claude-code": {
     "first_seen_ts": 1755610000.0,
     "count_in_window": 4,
     "last_notified_ts": 1755612000.0
   }
 }
}
```

- Tuple keys are `"<category>|<actor_bucket>"`. Category names, agent
  names, and bucket names must all match `[a-z0-9_-]+` (enforced at
  registry/config load; invalid names rejected with a NOTIFIER-ERROR log
  line) — which makes both the `|` state-key separator and the `@`
  config-key separator unambiguous. `degraded` is `null` or a short reason
  string; `degraded_ts` is its timestamp sibling for TTL expiry.
- **Locking + crash safety** (D12): all access serializes on a dedicated
  lock file `notify-state.lock` beside the hot state
  (`fcntl.flock` on the lock fd — never on `notify-state.json` itself,
  because atomic replace changes its inode). Acquire with `LOCK_EX |
  LOCK_NB` plus short bounded retries (5 × 20 ms); if still contended,
  give up into the fail-closed path — the notify chain may run inside
  watcher loops, so it must never hang on a lock. (README's "hot path
  never blocks" is written about the llmsnitch hook handler; this bounded
  discipline keeps the notify chain in the same spirit.) Read-modify-write
  under the lock: read the hot state, mutate, write to
  `notify-state.json.tmp`, `os.replace()` over the real file. A crash
  mid-write can only lose the tmp file, never the hot state. It stays
  small (≤ a few hundred tuples), so whole-file rewrite under one lock is
  the right rhythm.
- Corrupt JSON / unknown version → move the hot state aside to `.bak` and
  rebuild — but **recover `install_ts` from the earliest
  `events-YYYY-MM-DD.ndjson` filename date** (the cold trail knows when
  this install started), so a hot-state reset can never silently re-arm
  the 24h cold-start suppression. Also set the degraded flag with reason
  `state_reset` so the rebuild is visible in `fs-coil status`. If no ledger
  files exist either, this genuinely is a fresh install: stamp `now`.
- `install_ts` is stamped when the file is first created — it anchors the
  cold-start window (D23). Creation happens under the same `flock` as every
  other access, so the root daemon and the user agent racing on first run
  produce exactly one `install_ts` (and the ownership rule above makes the
  root-created file user-owned).
- Test seams: `LLMSNITCH_NOTIFY_DIR` overrides the ledger/digest directory
  and `LLMSNITCH_HOT_STATE` overrides the hot-state path — unit tests
  point both at tmp dirs; production never sets them.

### Window resolution order (D13, D20)

For a tuple `(category, actor_bucket)` on surface S, the effective window is
the first defined of:

1. `[notify]` `window_<category>@<actor_bucket>` — per-tuple override
2. `[notify.<S>]` `window_<category>` — per-surface category override
3. `[notify]` `window_<category>` — global category override
4. the code default from the category enum

(This realizes the map's merge order — D20's "agent-specific" tier is the
per-tuple `@<actor_bucket>` override, since the actor bucket is how an
agent appears in novelty math; then surface-specific → global → code.)

## Config schema

Three axes (D20) in the existing INI at `~/.config/llmsnitch/config`,
parsed with the existing `bridge.load_section` pattern (per-key fallback,
one malformed value never resets the others). **Every key has a code
default; the notify layer must work with the `[notify]` sections entirely
absent** — no ticket writes config as a required step; the example below is
what a user *may* write.

**Surface → config-section mapping** (fixed, in code):

| Surface id | Section consulted |
|---|---|
| `fs-coil-light`, `fs-coil-deep` | `[notify.fs-coil]` |
| `config-audit` | `[notify.config-audit]` |
| `session-check` | `[notify.session-check]` |

Only these section names are consulted; anything else under
`[notify.*]` is ignored (so a stray `[notify.fs-coil-light]` has no
effect). `enabled = false` in a surface section stops that surface's
*paging* only — its events still ledger; `[notify] enabled = false` does
the same for all surfaces. Both compose as AND with `outlet_nc` (decision
chain step 7).

Full worked example:

```ini
[notify]
# Global cross-cutting knobs.
enabled = true                 # master switch; false = ledger-only, no pages
outlet_nc = true               # Notification Center banners
outlet_digest = true           # the digest's HEALTH banner only (T601) —
                               # the digest FILE is always written (D18)
degraded_flag_ttl = 24h        # degraded flag auto-expires after this
cold_start = 24h               # learning window after install (D23)
# critical_patterns = ~/.ssh/**, ~/.aws/**   # deny rules tagged critical
                                  # (D23): comma-separated exact deny-pattern
                                  # strings; pierce cold start
# Category window overrides (see resolution order in the spec):
window_deny_write = 1h
window_agent_self = 24h
# Per-tuple override — category@actor_bucket:
window_deny_write@git = 4h

[notify.fs-coil]               # governs BOTH fs-coil-light and fs-coil-deep
enabled = true
window_deny_read = 5m

[agent.claude-code]            # registry axis — identification, not policy
# Extends/overrides the built-in entry; lists are comma-separated.
paths = ~/.claude, ~/.claude.json
cache_paths = ~/.claude/plugins/cache
exes = claude, Claude
signing_ids = com.anthropic.

[agent.cursor]                 # example: adding a signing id once observed
signing_ids = com.todesktop.230313mzl4w4u92
```

Registry sections merge onto the built-ins by agent name: a listed key
replaces that key's built-in list; unlisted keys keep the built-in. A
section for an unknown name registers a brand-new agent (D17).

The T001 stopgap key `suppress_claude_self` is deleted in migration T007 —
the `agent_self` category subsumes it.

## Delivery outlets

Four (D18 — the map calls them "delivery surfaces"; *outlet* is the
glossary term, since Surface is reserved for producers). Every rendered
line obeys the actionability doctrine: name the decision, name the actor,
respect novelty.

### 1. Notification Center (immediate)

Fires only when the pipeline's gates all pass. Rendering (defaults built
from fields when the caller passes no `title`/`message`):

- Title: `🦍 <actor_bucket> · <category>` (deep) / `🐍 …` (light) —
  keeps the existing per-surface glyphs.
- Message: subject (tilde-shortened), actor line (`↳ exe (via rexe)`),
  rule/verdict line, and an action line per the category table (e.g.
  `investigate: fs-coil logs`).
- Mechanics preserved from `notifier.py`: terminal-notifier binary, unique
  `-group` suffix per banner (macOS otherwise collapses repeats),
  `launchctl asuser <uid> sudo -u <user>` when running as root, icon
  resolution unchanged. Delete only `_should_emit`/`_last`/`_cooldown`.
- **Click** (`.wayfinder/notification-click`, 2026-09-22/26): every banner
  carries `-open file://<newest digest-YYYY-MM-DD.html>` — the digest's
  browser twin (§3), so a click opens the digest in the default browser on
  any OS (the `.txt` default handler is an IDE for most developers; a
  Windows toast reaches the same file with `launch="file:///…"`). No
  digest yet (first day) → no click action. The URL derives from the
  directory listing only, never from the row, and is `Path.as_uri()`
  escaped. A `-message` whose first character is one of `[({"-<` is
  prefixed with `\` — terminal-notifier's `NSUserDefaults` parsing
  otherwise rejects the value and the banner is lost. `-sender` was
  removed in terminal-notifier 3.0 and is no longer passed.

### 2. On-demand CLI recall — `fs-coil noise`

Reimplemented over the ledger (T001's log-grep version is replaced; the
command name survives). Signature:

```
fs-coil noise [--category X] [--actor B] [--days N] [--all]
```

- Default: suppressed rows (`notified == false`), grouped by category, then
  actor bucket: count + last 10 rows
  (`ts  subject  actor_bucket  novelty_reason`).
- `--days N` selects *calendar-day ledger files*: today's plus the N−1
  previous days' (default 1 = today's file only — same semantics as the
  current `cmd_noise`; minimum 1, values below are clamped).
- `--all`: include notified rows too (full recall). All flags compose as
  AND filters (`--all --category deny_write --days 7` = every `deny_write`
  row, paged or not, from the last 7 daily files).
- Empty result prints the config hint (how to tune windows), mirroring the
  current UX.

### 3. Daily digest

Amended by T601 (.wayfinder/digest-outlet, 2026-09-14) — supersedes the
09:00 / threshold-banner design that preceded it.

- `fs-coil digest [--full] [--show] [--prune]`, run daily at **10:00** by
  its own user LaunchAgent `com.slav-it.llmsnitch-digest` — half an hour
  after the 09:30 patrol, so the digest can report whether the patrol ran.
  The plist is generated, never hand-written: `fs-coil digest
  --install-agent` prints it, `--install-agent --write` writes it to
  `~/Library/LaunchAgents/` and bootstraps it (mirrors `llmsnitch patrol`).
  ProgramArguments: `~/.local/bin/fs-coil digest --prune` (the pipx shim;
  `/usr/local/bin` is the deep daemon's path, not the user CLI's). Stdout /
  stderr to `~/Library/Logs/llmsnitch/digest.{out,err}`.
- **Window**: the trailing 24 hours — precisely, from the previous digest
  file's mtime (newest `digest-*.txt` other than today's) to now, so a
  missed day is covered by the next digest; capped at 7 days; 24h when no
  previous digest exists.
- **File**: always writes `~/Library/Logs/llmsnitch/notify/digest-YYYY-MM-DD.txt`
  (0600, chown'd to the console user when euid is 0 — the same
  `_mkdir_owned`/`_chown_user` discipline as the ledger). Unconditional
  (D18); no config key disables it. Alongside it, a **browser twin**
  `digest-YYYY-MM-DD.html` — the same text `html.escape`d inside `<pre>`,
  same permissions — is the banner click target (outlet 1;
  `.wayfinder/notification-click`). `prune --target notify` covers both. `--show` prints the newest digest
  file; `--full` lifts the one-screen cap on section ②; `--prune` runs
  `prune --target notify` after writing (one plist command does both).
- **Content, in order** (every line: Decision / Actor / Novelty):
  ① **health** — last patrol run (newest `~/.llmsnitch/scans/*/meta.json`
    with `trigger == "patrol"`; missed if older than 26h or absent),
    last dep-audit run + bulletin age (from `~/.llmsnitch/depaudit-state.json`,
    stamped by `llmsnitch depaudit` at the end of every completed run;
    missed if older than 26h or absent, stale if bulletin age > 14 days
    or unknown), degraded flag (`notify.get_degraded()`), and the count of
    ledger lines the reader skipped as garbage.
  **open findings** — a one-line standing readout follows ① health:
    `open findings (last patrol): scan Nc/Nh/Nl (llmsnitch scan --report)
    · dep-audit Nc/N (llmsnitch depaudit) · N waived`, sourced from the newest patrol
    `meta.json`'s `findings_by_severity` and `depaudit-state.json`
    (`findings`, `findings_critical`); the `· N waived` suffix (from
    `findings_waived`) appears only when a config-audit Waiver is in force.
    Pull-only — never banners, never
    calls `notify()`. Persists regardless of the 7-day novelty window
    below, so a finding that has aged out of ② is still visible until
    resolved. Zero findings → `open findings: none`.
  ② **new since last digest** — subjects `(category, actor_bucket,
    subject)` in the window that did not appear in the ledger during the
    7 days before it; ordered critical → high → lesser (low severity /
    `record_only`, i.e. new unattested agents, dep-audit lesser findings),
    grouped by category with that category's `CATEGORIES` decision line
    once per group. Known repeats are never listed individually. Subjects
    of categories whose decision line is `none — digest only` are not
    listed either — their count appears in the ② header and in ③. Capped
    at 20 subjects unless `--full`.
  ③ **counts** per category × actor_bucket: rows, and new / known /
    resolved subject counts — resolved = seen in the previous window of
    equal length, absent in this one.
  ④ **noisiest** — the five subjects with the most rows in the window.
  Phase 2's anomaly section, when it ships, follows ④.
- **New / known / resolved are subject-level**, computed from row
  presence across ledger files — *not* from `novelty_reason`, which is
  tuple-level (`category|actor_bucket`) and marks an arbitrary first row
  per patrol as `window_expired`.
- **Banner** — health only. Iff `[notify] outlet_digest` (default true)
  and at least one health condition holds (patrol missed, dep-audit
  missed, bulletin stale, degraded flag set), the digest routes **one**
  call through `notify("digest", "watcher_health", <conditions joined>)`
  under the `CATEGORIES["watcher_health"]` row (24h window, high, action
  `fs-coil digest --show`). Because it goes through `notify()`, the usual
  gates apply too — `outlet_nc`, `enabled`, cold start, and the 24h
  novelty window on the `watcher_health|llmsnitch` tuple (a second
  unhealthy day ledgers `window_repeat`, no re-page). Findings **never**
  banner from the digest: the per-event gates already decided (D18
  amended; the 20-rows/category threshold is dropped).
- `fs_coil` never imports `llmsnitch`: producers stamp small JSON state
  files under `~/.llmsnitch/` (respecting `LLMSNITCH_DIR`), the digest
  reads them.

### 4. `fs-coil status` — degraded flag

- `fs-coil status` prints the degraded flag as a key-value row (good=false
  styling) so the flag is visible without any dashboard.
- The TUI pane (`fs_coil/render_notify.py`, formerly outlet 4) is
  **dropped** — ruled out of scope on the digest-outlet map (2026-09-14):
  the digest file is how this user reviews, not the TUI.

## Migration plan

Five sequential tickets (D26), rip-and-replace (D24). Each ticket ends with:
run the full test suite, then install (`sudo cp` the changed files from the
repo into `/usr/local/share/llmsnitch/fs_coil/` / `/usr/local/bin/`, then
restart the affected service), then verify its done criteria. Execute in
order; each ticket leaves the system working.

Restart commands: light agent `launchctl kickstart -k
gui/$(id -u)/com.slav-it.fs-coil`; deep daemon `sudo fs-coil restart`;
wrappers need no restart (invoked per-run).

### T003 — Vendor the fs-coil tree into this repo

- **Create**: `fs_coil/` (verbatim copy of `/usr/local/share/llmsnitch/fs_coil/`,
  minus `__pycache__` at every depth — use `rsync -a --exclude='__pycache__/'`,
  not `cp -R` + a top-level delete), `bin/fs-coil`, `bin/session-shed`,
  `bin/agent-flick` (verbatim from `/usr/local/bin/`, copied with `cp -pL`:
  `-L` vendors file content if any is a symlink, `-p` keeps the exec bit,
  which git records).
- **Touch**: nothing else. No behavior change, no edits — the commit is the
  baseline the later diffs read against.
- **Executor traps**: the source tree is root-owned — try an unprivileged
  copy first; if it needs sudo, `chown -R` the repo copies back to the user
  afterward (root-owned files in the repo break later `git add`). Stage with
  `git add fs_coil bin` only — never `git add -A` (untracked non-ticket dirs
  like `.wayfinder/` must stay out). The per-ticket install/restart step is a
  deliberate no-op here: repo and installed files are byte-identical, the
  empty diff is the proof.
- **Done criteria**: `diff -rq --exclude __pycache__ fs_coil /usr/local/share/llmsnitch/fs_coil`
  is empty; same for the three bin scripts;
  `find fs_coil -name __pycache__ -o -name '*.pyc'` is empty;
  `test -x bin/fs-coil -a -x bin/session-shed -a -x bin/agent-flick`;
  the copy is committed and `git log --stat -1` shows only `fs_coil/*` and
  `bin/*`; `python3 tests/test_llmsnitch.py` still passes (the vendored
  package is not imported by the llmsnitch package, so nothing breaks — if
  the no-network-imports grep unexpectedly sweeps the vendored tree, STOP
  and report rather than editing vendored code).
- **Delete**: nothing.
- **Test strategy**: the diff/find/test commands above are the test.

### T004 — Core notify engine (library only, no callers)

- **Create**: `fs_coil/notify.py` (category enum + windows, `parse_window`,
  ledger append, hot-state store with flock, novelty gate, cold start,
  degraded flag, `notify()` pipeline), `fs_coil/agent_registry.py`
  (built-in table, `[agent.*]` merge, `attribute_actor`),
  `tests/test_notify.py`.
- **Touch**: `fs_coil/deny_rules.py` only to add the (empty)
  `CRITICAL_DENY_PATTERNS` frozenset; nothing else existing.
- **Delete**: nothing.
- **Done criteria**: all new tests pass; no existing test breaks; a REPL
  smoke call `notify("fs-coil-light", "deny_write", "~/.ssh/config",
  deny_pattern="~/.ssh/**")` under `LLMSNITCH_NOTIFY_DIR`/
  `LLMSNITCH_HOT_STATE` overrides **with `cold_start = 0` in config** (or
  a backdated `install_ts` in the fresh hot state — without one of these
  the learning window correctly forces False) writes a ledger row and
  returns True first call / False second call, default outlets on.
- **Test strategy**: unit tests against tmp dirs with env-var overrides for
  ledger dir and hot state, and an injectable clock (`notify(..., _now=)`
  or module-level `_now()` monkeypatched). Cover: first_seen pages,
  window_repeat suppresses, window_expired re-pages, edge (threshold_breach)
  pages every call, cold-start suppresses high (including threshold_breach —
  step-5 precedence) but not critical, a `critical_patterns`-tagged deny
  pattern pierces cold start (D23), `record_only=True` writes the row with
  `notified=false` and never banners, degraded flag set on forced ledger
  IOError and notify() returns False without raising, hot-state version
  mismatch / corrupt JSON moves aside + recovers `install_ts` from the
  earliest ledger filename + sets `degraded=state_reset`, concurrent append
  rows stay intact (two processes, 500 rows each, all parse), invalid agent
  name (`bad@name`) rejected at registry load.

### T005 — Wire fs-coil light + deep through `notify()`

**Light half executed by T801 (`.wayfinder/quiet-light`, 2026-09-22)** with
these deviations from the text below, kept as history: `agent_registry.py`
had been deleted as dead code (`53b1ab4`), so attribution is a seven-line
territory table plus `classify_light` inside `light_watcher.py` — path-only,
the ceiling this section already names; low-severity categories are passed
`record_only=True` by the caller (scan.py's precedent) since the engine's
step 6 does not consult severity; `Notifier._should_emit` stays because
`monitor.py` still calls it. The **deep half** (monitor.py, `_low_noise` →
`is_signed_self_read`) is not done — the daemon is not loaded; see that
map's fog.

- **Touch**: `fs_coil/light_watcher.py` (deny hits → `attribute_actor` +
  `classify_event` + `notify()`; **delete** `load_notify_suppress` and
  `match_suppress` — the stopgap's watcher half),
  `fs_coil/monitor.py` (deny hits → same pipeline with `pinfo`; keychain
  execs → `keychain_access` directly; **delete** `_low_noise` — its
  predicate moves to `is_signed_self_read(pinfo, path)` in
  `fs_coil/agent_registry.py`, the one home, per D25),
  `fs_coil/notifier.py` (**delete** `_should_emit`, `_last`, `_cooldown`;
  `Notifier` keeps icon + delivery mechanics only).
- **Create**: nothing — new tests extend `tests/test_notify.py`.
- **Delete** (summary of the deletions embedded above, plus one more):
  `load_notify_suppress`, `match_suppress`, `_low_noise`,
  `Notifier._should_emit`/`_last`/`_cooldown`, and both startup "armed"
  banner `Notifier` calls in `monitor.py` and `light_watcher.py` (the
  startup *log lines* stay — liveness is pull, per the doctrine note in
  Architecture).
- **Done criteria** (run with `cold_start = 0` in
  `~/.config/llmsnitch/config`, or a backdated `install_ts` — a fresh
  install's learning window otherwise suppresses the banners below):
  `fs-coil light` foreground run (`stdout_only=True` — the `light`
  subcommand): `touch ~/.claude/settings.json` produces a ledger row with
  `category=agent_self, notified=false` and no banner; `touch
  ~/.ssh/spec-test && trash ~/.ssh/spec-test` produces `deny_write`. Then
  under the LaunchAgent (`light-agent`, `stdout_only=False` — "stdout_only"
  is the existing flag on `run_light_monitor`/`run_monitor`, exposed as the
  `light` vs `light-agent` subcommands): agent startup posts NO banner (the
  armed banner is deleted; the startup log line still appears), the first
  `deny_write` posts one banner, a second touch within 1h produces
  `window_repeat` and no banner.
  Predicate-equivalence tests for `_low_noise` → `is_signed_self_read`
  pass (same inputs, same suppress verdicts — signing-id match,
  bundle-layout fallback, and the attacker-named `/tmp/claude.app/` case
  still *not* suppressed). Deep-mode smoke (after install + `sudo fs-coil
  restart`): `sudo fs-coil test` runs the rewired deep loop foreground;
  from a Claude Code session, read a watched path — a `deny_read` or
  `keychain_access` ledger row appears with `pinfo` populated and a real
  `actor_bucket`. (Live agent-keychain suppression is opportunistic to
  observe; its correctness rides on the predicate unit tests.)
- **Test strategy**: port `_low_noise`'s semantics as table-driven tests
  BEFORE deleting it; foreground smoke on both modes; existing tests green.

### T006 — Wire session-shed + agent-flick

> **Retired (2026-08-27, `.wayfinder/rd-triage/map.md`)**: the repo copies of
> these wrappers were cleared (upstream binaries absent); this ticket is
> moot unless the wrapped upstreams are ever reinstalled. Kept for the
> track B record. Original ticket text follows.

- **Touch**: `bin/session-shed`, `bin/agent-flick` — both scripts define
  local `_on_breach` / `_on_recover` callbacks and pass them to
  `bridge.edge_alert(state_path, verdict, _on_breach, _on_recover)` (see
  the vendored `bin/session-shed` near its `edge_alert` call). Change ONLY
  the callback bodies: in `_on_breach`, `Notifier().notify(...)` becomes
  `notify("<session-shed|agent-flick>", "threshold_breach", <subject>,
  actor_bucket="claude-code")` — the wrappers audit Claude Code sessions,
  so the monitored agent is the actor (AGENTS.md Actor gate), and
  `<subject>` names the breaching session id when the wrapped tool exposes
  one (e.g. `"session 8f3a: health 40 < 70"`), else the verdict
  summary alone. In `_on_recover`, the same call with `record_only=True` —
  a recovery names no decision (AGENTS.md gate 1), so it is ledgered for
  the digest, never bannered. `fs_coil/bridge.py` is untouched —
  `edge_alert` remains the transition detector, and that is what makes
  `threshold_breach` calls edge-certified: the callbacks only ever run on a
  real transition, so `notify()` needs no transition parameter and its
  0-window pages every call it receives.
- **Create**: nothing.
- **Delete**: nothing.
- **Done criteria** (cold start disabled or expired, as in T005): with a
  hand-edited `state.json` verdict, a simulated pass→breach run posts
  exactly one banner and one ledger row with `novelty_reason=edge`;
  repeating the same breach verdict posts nothing (edge_alert never invokes
  the callback — verify the ledger gained no row either); breach→pass
  writes exactly one recovery ledger row (`notified=false`) and NO banner;
  first-ever healthy run stays silent (existing bridge guarantee
  preserved).
- **Test strategy**: unit-test the callbacks with a stubbed notify;
  end-to-end via `session-shed check` against a fixture state dir.

### T007 — Delivery outlets + stopgap cleanup + docs

**Executed by T601 (.wayfinder/digest-outlet, 2026-09-14)** with these
deviations from the text below, which is kept as history: the dashboard
pane (`fs_coil/render_notify.py`) is **dropped** — out of scope on the
digest-outlet map; `cmd_digest` lives in `fs_coil/digest.py` and the shared
ledger reader in `fs_coil/ledger.py` (commands.py's 250-line cap); the
`--date` override is replaced by an injectable clock on the Python API
(tests call `cmd_digest(now=…)`, not a CLI flag); the banner rule is the
health-only one in §3. The live-config `suppress_*` deletion and the
`launchctl print` check are T602's (activate).

- **Touch**: `fs_coil/commands.py` (`cmd_noise` reimplemented over the
  ledger; new `cmd_digest`; `cmd_prune` gains `--target notify|logs`;
  `cmd_status` prints the degraded flag), `fs_coil/cli.py` (dispatch +
  USAGE for `digest`, `noise` flags, `prune --target`).
- **Create**: `fs_coil/ledger.py`, `fs_coil/digest.py`; the digest
  LaunchAgent plist is generated by `fs-coil digest --install-agent`
  (print) / `--write` (install), mirroring `llmsnitch patrol`.
- **Delete** (the T001 stopgap's remains — a manual live-config edit, the
  one step in this migration outside the repo): **every `suppress_*` key**
  (the stopgap's key shape — `suppress_claude_self` is the one known
  instance, but the deletion keys on the prefix, not the literal) and its
  comment block from `~/.config/llmsnitch/config`'s `[notify]` section.
  Do NOT write any new keys in their place — every `[notify]` key has a
  code default and the layer runs correctly with the section empty or
  absent; the schema in this spec is what a user *may* add.
- **Docs**: update the vendored `fs_coil/AGENTS.md` and repo `README.md`
  (new commands), CLAUDE.md commands block.
- **Done criteria**: `fs-coil noise` groups ledger rows; `fs-coil digest`
  writes the digest file and banners on health conditions only;
  `fs-coil status` shows `degraded` when the flag is hand-set in the hot
  state; `grep -E "^\s*suppress_" ~/.config/llmsnitch/config` returns
  nothing (T602); `launchctl print gui/$(id -u)/com.slav-it.llmsnitch-digest`
  exits 0 (T602); full test suite green.
- **Test strategy**: synthetic fixture ledgers seeded via
  `tests/_seams.seed_ledger` (never real subjects); injectable `now`;
  render functions return strings — assert on content.

## Deferred: content-based digest (phase 2)

Full design, deferred implementation (D19) — ships only after ≥ 30 days of
ledger accrual exists to compute against.

**Goal**: the digest should surface *volume anomalies* — a known-benign
tuple suddenly chattering — which per-event novelty windows structurally
cannot see (they suppress repeats; they never notice "10× more repeats than
usual").

**Algorithm** (runs inside `fs-coil digest`, pure ledger read, no new
state):

1. For each novelty tuple seen yesterday, read up to the last 30 daily
   ledger files and compute the tuple's daily event counts.
2. Require ≥ 7 days with data for the tuple; otherwise skip (cold tuples
   can't have a baseline).
3. Compute mean μ and population stddev σ of the daily counts (yesterday
   excluded).
4. **Trigger**: yesterday's count fires an anomaly line iff
   `count > μ + 2σ` **and** `count ≥ 5`. The absolute floor stops σ≈0
   tuples (e.g. steady 1/day) from flapping on a single extra event.
5. Anomaly lines render as a fifth digest section after ④ (noisiest) as:
   `⚠ <tuple>: <count> events yesterday vs baseline <μ>±<σ>/day — action:
   fs-coil noise --category <cat> --days 2`.

**Ledger fields it needs**: none beyond the v1 row schema — `ts`,
`category`, `actor_bucket` suffice. (This is why the schema ships complete
in T004 even though this section is deferred.)

**Non-goals**: no ML, no seasonality/weekday modeling, no per-path
granularity (tuples only), no real-time anomaly pages (digest only), no new
on-disk state. If 2σ proves too twitchy, the knob is a single
`digest_anomaly_sigma` config value — not a new algorithm.

## Out of scope

Copied from the map — deliberately beyond this effort; return only via a
fresh wayfinder map:

- Multi-user / multi-host support — llmsnitch is a per-user tool.
- Any network delivery channel (Slack, email, webhook) — no network code,
  test-enforced.
- Any GUI dashboard beyond the existing `fs-coil dashboard` TUI.
- Telemetry / anonymized usage reporting — excluded by policy.
- Deep-mode Endpoint Security replacement (eslogger stays; watcher redesign
  is orthogonal).
- Rewriting the deny-list matcher or the fswatch integration.
- Cross-machine correlation of alerts.

## Open questions

Left open deliberately; neither blocks any migration ticket.

1. **Signing ids for codex / aider / copilot / cursor / windsurf / agy** —
   blocked on real observed values (guessing a signing id into a
   *suppression* path would be a security hole). The registry ships them
   empty; exe/path signals still attribute these agents. Fill in via
   `[agent.<name>] signing_ids = …` after running
   `codesign -dr - <app bundle>` on the installed app. Owner: user, as the
   agents get installed.
2. **Digest LaunchAgent hour** — 10:00 (T601: after the 09:30 patrol,
   so ① health can report that run). A taste knob the user edits in the
   plist; no config key for it in v1 (the plist IS the config).
