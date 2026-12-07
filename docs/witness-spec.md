# Witness spec v1 — the Ledger as a second witness

Accepted 2026-10-23 (map `.wayfinder/token-signals/map.md`, tickets 01–08).
Vocabulary (**Ledger**, **Unwitnessed work**, **Signal set**, **Surface**) is
canon in `CONTEXT.md`. Actionability per `AGENTS.md` (Decision, Actor,
Novelty). Claude Code only: codex's Ledger is its only account, so there is
nothing to compare it against.

## What it detects

**Unwitnessed work**: a hole in llmsnitch's hook record that Claude Code's
own Ledger exposes. Two tests, both read-side, both over the Ledgers on disk
(`$CLAUDE_CONFIG_DIR` or `~/.claude`, `projects/*/<session_id>.jsonl` plus
`projects/*/<session_id>/subagents/**/*.jsonl`). A session's Ledger is the
parent file plus all its subagent files, compared against the parent
session's record in the store.

### Turn test

Every Ledger turn-end is a `system` line with `subtype: stop_hook_summary`
whose `hookInfos[].command` lists the Stop hooks that ran. llmsnitch's hook
is the entry whose command contains `llmsnitch hook ` (a bare `llmsnitch`
also matches repo paths such as `llmsnitch-cli`).

- **Witnessed turn**: the summary lists llmsnitch's hook.
- **Unhooked turn**: it doesn't.
- **Erroring turn**: `hookErrors` names llmsnitch's hook.

No threshold: one turn is enough. Needs no ids, so it covers every Ledger on
disk. Measured 2026-10-23: exact on about 1,100 turns in 33 sessions
(summaries listing the hook = stored Stop rows, 0 misses).

### Call test

Ledger `tool_use` blocks, **deduplicated by `id`** (the Ledger repeats blocks,
up to 2.6× in practice), against hook rows carrying the same `tool_use_id`
(Pre or Post). A call is **missed** when:

- its result exists and doesn't have `is_error: true` (calls rejected at input
  validation never reach PreToolUse and produce `is_error` results; this
  removes the only noise floor measured: 35 of 35);
- it falls in a witnessed turn (calls in unhooked turns belong to the turn
  test's finding, not one finding each);
- the session is **comparable**: its record has at least one row with a
  `tool_use_id`. Others are reported "not comparable", never "clean". No
  fallback to per-tool counts.

Calls with no result yet (in flight) are skipped. Tools that appear only in
the record (`StructuredOutput`, …) don't matter: only the Ledger→record
direction is checked.

### Findings

| Finding | When | Decision (action line) | Actor | Novelty |
|---|---|---|---|---|
| `no hooks` | a Ledger with model calls and no stored session, or no witnessed turn at all | re-wire: `llmsnitch setup --write` from a plain terminal | first session id, cwd, first turn time; N sessions | consecutive sessions roll into one stretch: "no hooks since <time>, N sessions" |
| `record stopped partway` | a witnessed turn followed by unhooked turns in the same session | investigate who changed the hook wiring and what ran after | session id, cwd, last witnessed turn, first unhooked turn, turns after, permission-mode changes between | always individual |
| `hook erroring` | any erroring turn | fix the install (`pipx install --force …`) | session id, turn time | rolls up per stretch, like `no hooks` |
| `missed call` | any missed call | investigate that call: `llmsnitch show <id>` | session id, tool name, the call's Ledger time | always individual |

**While you were away**: when a finding's span overlaps a Ledger absence
marker (an `away_summary` system line), the finding carries the suffix
`while you were away`. It is an annotation only, never a finding of its own.
v1 reads `away_summary` only (verified present in real Ledgers). Turns not
started by the user (`turnOrigin` / `promptSource`) join only if a probe of
real Ledgers shows values that clearly mean "not the user" — scheduled,
loop, and the like (`.wayfinder/token-signals/tools/transcript_shape.py`
prints them).

### Ledger fields read (metadata only)

`type`, `subtype`, `timestamp`, `sessionId`, `isSidechain`, `agentId`,
`hookInfos[].command`, `hookErrors`, `permissionMode`,
`message.content[].type|id|name` for `tool_use`,
`message.content[].tool_use_id|is_error` for `tool_result`. Never message
text, thinking, tool inputs or results, or cost fields (`costUSD`,
`totalCostUSD`).

## Surfaces

### `llmsnitch witness [--since DUR] [ID]`

Read-side command, same shape as `rules`. Default window `7d`. Exit codes:
`0` clean, `1` any finding, `2` operational (Ledger dir unreadable, store
missing). `check` is unchanged.

```
$ llmsnitch witness --since 7d
[BREACH] 3 Unwitnessed work finding(s) in 31 Claude Code session(s)

  record stopped partway   3619f360  2026-10-21 14:02  ~/Repos/foo
    last turn with the hook 14:31 · first without 14:33 · 22 turns after
    permission mode default → bypassPermissions at 14:32 · while you were away
    → investigate who changed the hook wiring and what ran after 14:31

  missed call              bf0fccaf  2026-10-19 10:44  ~/Repos/bar
    Bash at 10:51:07 has no hook event; the Stop hook ran that turn
    → investigate that call: llmsnitch show bf0fccaf

  no hooks since 2026-10-22 09:12   4 session(s), first a6164eb2  ~/Repos/baz
    → re-wire: llmsnitch setup --write (from a plain terminal)

  call test not comparable: 24 session(s) recorded before tool_use_id capture
```

Clean: `[OK] 31 session(s) witnessed: 1,104 turns, 2,389 calls (24 not comparable for the call test)`.

### `show`

One line after `tools`, read only if the Ledger is still on disk:

```
witness   4/4 turns with the hook · 25/25 calls hooked (2 rejected before running)
witness   14/14 turns with the hook · calls not comparable (recorded before ids)
witness   Ledger gone (older than ~30 days)
```

### `recap`

One line under a session's block, only when it isn't clean:

```
unwitnessed: record stopped at 14:31, 22 turns after — llmsnitch witness 3619f360
```

### Patrol and notify

`scan --patrol` runs witness in the same process, like dep-audit (T508),
worst exit code wins (`1` is never masked by `2`). Each finding becomes a
notify row: surface `hook-witness` (added to `CONTEXT.md`'s **Surface**
list when built), new category `unwitnessed_work`:
`("24h", "high", "investigate the session; detail: llmsnitch witness")`.
`actor_bucket` is `claude-code`; the subject is the finding line (kind,
session prefix, cwd, time, the away suffix).

Banners: one per `record stopped partway` and `missed call` finding. `no
hooks` and `hook erroring` page once when the stretch starts, then go
`record_only` (digest) until a witnessed turn ends the stretch. The notify
ledger outlives the ~30-day Ledgers, so findings survive their evidence.
The patrol needs no plist change.

## Persistence changes

- `hook._finalize` additionally writes `meta.tokens_by_model`: the per-model
  totals `transcript.usage_from_transcript` already returns. SubagentStop
  rows carry the same breakdown. This fulfils the Signal set for Claude.
  Counts only, never priced.
- Delete codex per-call `usage` events (`harness.py:106-108`). Nothing reads
  them; no per-call timeline is kept at rest. Rows already stored stay.
- Nothing new is captured at Stop for the witness: no Ledger path, hash,
  ids or edited paths. The only record-side requirement is `tool_use_id` on
  hook rows (written since the 2026-10-23 reinstall).
- No backfill. Older Claude sessions keep a single `total_tokens`.

The hook hot path is untouched apart from the `_finalize` addition: it never
blocks, raises or prints.

## Dropped (null outcomes)

- **Off-baseline session** (ticket 05). Tokens per tool call, read/write ratios,
  new model ids or sets, and odd hours all fail Decision or Novelty against
  the user's own history. Removed from `CONTEXT.md`.
- Tokens with no tool call, server-side web/advisor use, and Ledger edited
  files as evidence of Unwitnessed work (ticket 04).
- The server-side web/advisor information line in `recap` (ticket 08).

## Open

- **Ledger integrity:** a size + SHA-256 snapshot at Stop would catch an agent
  rewriting its Ledger after the hook saw it. Skipped; revisit if the turn
  test ever fires for real.
- **Subagent fan-out as a signal:** waits for a week of SubagentStop rows.
- **C14:** routing `rules` breaches (and the away annotation on them) into
  the digest. Separate owner decision.

## Build checklist

Tests use the existing seams (`LLMSNITCH_DIR`, `LLMSNITCH_NOTIFY_DIR`) plus
`CLAUDE_CONFIG_DIR` for the Ledger root — Claude Code's own setting for
relocating `~/.claude`, honoured in production too, as codex ingest honours
`CODEX_HOME`; stdlib runner (`tests/all.py`).

1. Ledger fixture: duplicated `tool_use` blocks, an `is_error` result, a
   subagent file, stop summaries with and without `llmsnitch hook`, one
   with `hookErrors`, an `away_summary` line.
2. One test per finding kind, plus clean, plus not comparable, plus "Ledger
   with no stored session".
3. The exit codes 0/1/2 of `witness`; `scan --patrol` worst-code merge.
4. `show` line in all three states; `recap` line only when not clean.
5. Notify rows: category `unwitnessed_work`; stretch findings page once,
   then `record_only`.
6. `_finalize` writes `tokens_by_model`; codex ingest writes no `usage`
   events; existing tests updated.
7. `test_no_network_imports` and the hot-path tests still pass.

Probe used to measure all of the above: `.wayfinder/token-signals/tools/ledger_vs_record.py`.
