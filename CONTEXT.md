# llmsnitch

Local-only tracing, health gating, and filesystem tripwires for AI
coding agents. This glossary is the canonical vocabulary for the notify
layer (`docs/notifier-spec.md`); code, config, ledger, and docs all use
these words.

## Language

**Surface**:
An alert-producing subsystem: `fs-coil-light`, `fs-coil-deep`,
`config-audit`, `dep-audit`, `hook-witness` (Unwitnessed work found
by holding the Ledger against the hook record), `hook-rules` (a **Breach** of
a **House rule** found in the Record), `session-check` (a session that ended
over the gate's thresholds, found by the **Patrol**), or a future watcher. (The `session-shed` / `agent-flick`
wrapper surfaces were retired 2026-08-27 — `.wayfinder/rd-triage/map.md`.)
_Avoid_: source, channel, tool

**Outlet**:
A consumption path a decided notification reaches the user through:
Notification Center, `fs-coil noise`, the daily digest, the TUI badge.
_Avoid_: channel, delivery surface

**Category**:
A code-defined enum value classifying what happened (`deny_write`,
`agent_self`, …). The unit of notification policy.
_Avoid_: type, class, kind

**Actor bucket**:
Normalized short name for who did it (`claude-code`, `bash`, `unknown`).
Drives novelty math.
_Avoid_: process name, agent name

**Territory**:
The registered path prefixes an agent owns (`~/.claude` and `~/.claude.json`
for Claude Code, `~/.codex`, …), with an optional cache sub-territory
(`~/.claude/plugins/cache`). In light mode, where events carry no process,
the territory a path falls in is the *only* actor signal: inside → that
agent's `agent_self` / `agent_plugin_cache`; outside every territory →
`deny_write` by `unknown`.
_Avoid_: agent dir, home dir, owned path

**Actor raw**:
The verbatim executable path of the acting process, recorded for forensics
only.
_Avoid_: exe, binary path

**Novelty tuple**:
The pair `(category, actor bucket)` — the key the novelty gate
deduplicates on.
_Avoid_: dedup key, event key

**Novelty window**:
Per-tuple duration during which repeats are suppressed (logged, not paged).
`0` means edge-triggered.
_Avoid_: cooldown, debounce

**Cold trail**:
The persistent append-only NDJSON event ledger; every successfully
processed event lands there, paged or not — a failing call leaves the
degraded flag as its trace instead.
_Avoid_: event log, history

**Hot state**:
The small locked JSON novelty index consulted on the hot path
(`notify-state.json`).
_Avoid_: cache, state file

**Degraded flag**:
Persistent marker set when the notify layer itself fails; discoverable via
`fs-coil status` and the dashboard, never pushed.
_Avoid_: error flag, health bit

**Cold start**:
The 24-hour learning window after install during which everything is
ledgered but only `critical` severity pages.
_Avoid_: grace period, warmup

**Edge-triggered**:
Fires only on a verdict transition (pass→breach, breach→pass), never on a
repeated state.
_Avoid_: on-change, delta alert

**Actor mismatch**:
A registered agent touching a different registered agent's directory; a
metadata flag on `deny_write`, always `critical`.
_Avoid_: cross-agent contamination

**Agent registry**:
The table of known agents and their identifying signals (paths, exe
basenames, signing ids); built-ins in code, extended via `[agent.*]` config.
_Avoid_: agent list, whitelist

**Actionability gates**:
The three tests from `AGENTS.md` every page must pass: Decision, Actor,
Novelty.
_Avoid_: notification rules

**Patrol**:
An unattended, scheduled run of the `config-audit` surface (`llmsnitch
scan` fired by a LaunchAgent), together with the dep-audit, witness, rules
and check passes. It ends with one line saying how each pass went. A manual
`scan` is not a patrol.
_Avoid_: cron scan, sweep, scheduled job

**Harness**:
An AI coding agent product whose activity llmsnitch traces (Claude Code,
Codex CLI, Cursor, …). The thing an adapter supports.
_Avoid_: agent (ambiguous with registry actors), tool

**Harness adapter**:
The per-harness declarative entry plus optional code hook that ledger-ingests
a harness's sessions into the store — coupled with that harness's
agent-registry entry (contract: `docs/harness-adapter-contract.md`).
_Avoid_: plugin, integration, connector

**Ledger**:
The session/trace files a harness already writes on its own; ledger
ingestion parses them after the fact — the universal capture mode, requiring
no hook install and leaving the harness unmodified.
_Avoid_: transcript sweep, log scraping

**Record**:
What llmsnitch has stored about what agents did on this host: each session's
hook-recorded events plus whatever was ledger-ingested for it. The thing the
operator reads afterward and a reviewer cites. Scan results, the **Bulletin**
cache and the notify ledger (**Cold trail**) are not the Record. A
sensitive-file trip lives in the notify ledger; it is tied to a session
only by time and path.
_Avoid_: log, trace, audit trail, history

**Signal set**:
The closed per-session list every adapter must produce: model ids, token
counts per model, session start/end, cwd/project, error count. Anything
beyond it is optional enrichment.
_Avoid_: metrics, telemetry

**Ingest cursor**:
Per-source-file incremental state (path, mtime, size, adapter version, offset
or hash) in `ingest-state.json` that keeps ledger sweeps cheap and idempotent.
A cursor written by an older adapter version is stale: the file is read
again.
_Avoid_: checkpoint, watermark

**Provenance**:
The `src` fields on a ledger-derived row — source file path, SHA-256,
mtime — pointing back at the original the row was normalized from.
_Avoid_: origin, source ref

**Deferred (tier)**:
Support state for a harness whose local traces exist but are not
stdlib-readable yet (e.g. zstd before Python 3.14); admission still passes,
only ingestion waits.
_Avoid_: unsupported, blocked

**Dossier**:
The single per-harness fact sheet (trace locations, config paths, hook
system, exes/signing ids, admission verdict) that feeds the
adapter, the registry entry, and later the scan seed table.
_Avoid_: profile, spec, survey

**Roster**:
The ordered list of harnesses queued for support: union of Ori's and the
OpenRouter cookbook's lists, popularity-ranked, admission-tested.
_Avoid_: backlog, matrix

**Admission test**:
The roster gate: a harness is adapter-eligible iff it writes local
trace/session files on disk; cloud-only harnesses fall to the companion
browser extension.
_Avoid_: eligibility check, filter

**Bulletin**:
The distilled advisory payload a provider publishes and the CLI consumes:
per-ecosystem package/version entries with severity and exploited-evidence
flags, cached locally and refreshed weekly.
_Avoid_: feed, CVE database, advisory list

**Intake**:
The evidence record that a specific package entered the machine through an
agent session — the population the `dep-audit` surface watches. Merely
being installed is not an intake; agent provenance is.
_Avoid_: install event, dependency (ambiguous), provenance (taken)

**Exercised**:
A package with machine-local evidence of use after intake: project source
imports it, or the project ran in an agent session after the install. The
gate that promotes an exploited-vulnerability finding to critical;
`malicious` findings never wait for it.
_Avoid_: reachable, invoked, used (vague)

**Digest**:
The once-daily rendered summary of the notify ledger's trailing 24 hours,
always written to disk after the patrol and read at a time of the user's
choosing; it banners only when the watchers themselves are unhealthy, never
to re-page a finding.
_Avoid_: report (taken by `scan --report`), summary email, daily alert

**Waiver**:
A user-granted exception silencing a specific finding on any surface,
carrying a reason, living until removed or the finding's underlying
condition changes in a way the surface defines as re-raising (dep-audit:
the advisory's severity escalates; config-audit: the set of matched
evidence for the rule × artifact changes).
_Avoid_: exception, allowlist entry, suppression, accept record

**Hook state**:
A non-executable file without a script extension living under a harness's
hooks directory — data a hook writes at runtime (a signal file, a
per-session marker, a config it reads back). Not a control surface: scanned
for secrets at rest, never fingerprinted for drift. Contrast **hook script**,
which runs.
_Avoid_: hook file, state file, session file

**Unattested agent**:
A directory matching agent-home heuristics (`scanrules.DISCOVERY_*`) that
sits outside every registered `TERRITORIES` prefix — a tool present on disk
with no dossier. Distinct from the `unknown` actor-bucket (which also covers
an intruder inside *known* territory). Emitted by the scan as
`unattested_agent_home` (high) / `unattested_agent_worktree` (low).
_Avoid_: rogue agent, unknown agent

**House rule**:
A named regex over a recorded tool call's input (usually the Bash command)
naming behavior the user forbids agents — built-in (`no-verify`,
`force-push`, …) or declared as `[rule.<id>]` in the gate config. Read-side
only: evaluated after the fact over stored events, never on the hot path.
_Avoid_: policy, guardrail, lint rule

**Breach**:
One PreToolUse matching a house rule, with its outcome paired by
`tool_use_id`: `ran`, `failed`, `denied`, or `unknown` (sessions recorded
before pairing). Denied and failed breaches are shown but don't fail the
gate — the guard worked.
_Avoid_: violation, hit, offense

**Recap**:
The read-side summary of what agents did in a time window — commits,
pushes, PRs, writes outside the session cwd, subagent fan-out, failures,
denials, breaches. Pulled by the user (`llmsnitch recap`), never
pushed. Contrast **Digest**, which summarizes the notify ledger.
_Avoid_: report, summary, standup

**Unwitnessed work**:
Work the harness's own **Ledger** shows happening with no matching entry in
the session's hook-recorded events: a turn that ended without llmsnitch's
hook running (or with it failing), or a tool call that ran with no hook
event of its own. Tokens spent and files edited are not evidence on their
own; calls the harness rejected before they ran don't count. A hole in the
record, whatever the cause: hooks unwired, broken, or rewired by the agent
itself. Needs two accounts of one session, so it exists only for harnesses
that have both a hook record and a Ledger; where the Ledger is the only
account, there is nothing to compare.
_Avoid_: rogue agent, gap, missing events, witness file

**Partial verdict**:
A verdict or rate whose inputs lacked a kind of evidence for some or all of
the span it covers: failures before failure capture began, a harness whose
error count has never been observed non-zero, a gate that judged zero calls,
strings that may have been cut without a mark. Always printed with what was
missing.
_Avoid_: gap, blind spot, incomplete, degraded

**Journal**:
The operator-run proof that the hook-recorded **Record** is unchanged since a
moment the operator chose. It proves "unchanged since", never "true when
written". It covers only what the hook recorded, and it means something only
while the operator holds a **Head** away from this machine. Not part of the
Record, and not the **Cold trail**.
_Avoid_: audit log, audit trail, integrity file

**Export**:
One sealing of the Record into the **Journal**, run by the operator from their
own terminal. It prints a **Head** to keep.
_Avoid_: backup, snapshot, dump

**Head**:
The short code an **Export** prints, kept by the operator off this machine
(on paper, or on a phone note that does not sync back). It is the one part of
the proof that an agent on this host cannot rewrite. The newest Head vouches
for every earlier Export.
_Avoid_: hash, checksum, token, key
