# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repo doctrine (read before editing)

- **`AGENTS.md`** — the Decision/Actor/Novelty test every user-facing alert must pass.
- **`CONTEXT.md`** — canonical vocabulary (Surface, Outlet, Category, Cold trail, Hot state, …). Use these words in code, config, and docs.
- **`docs/notifier-spec.md`** — the notify-layer destination.
- **`.wayfinder/*/map.md`** — decision records per effort (harness-team D01–D15, scan-rollout, submodule-clearout, rd-triage, dep-audit, digest-outlet, digest-rollup, drift-legibility, notification-click, quiet-light, quiet-patrol). Closed maps are history — never rewritten.
- **`docs/adr/`** — architecture decision records; `0001-bulletin-egress.md` (accepted 2026-09-11) establishes `bulletin refresh` as the product's only sanctioned network egress.

## Non-negotiable constraints

These are enforced by `tests/test_llmsnitch.py` — a change that breaks any of them fails the build:

1. **No network code.** No `urllib`, `socket`, `http.client`, `requests`. `test_no_network_imports` greps the package.
2. **Stdlib only, Python 3.9+.** `pyproject.toml` declares `dependencies = []` — this is a constraint, not a status. Never add a dep.
3. **The hot path (`hook.handle`) never blocks or raises.** Always returns 0, prints nothing, swallows every exception. If you're editing `hook.py`, preserve this contract.
4. **Redaction happens before disk.** `_SECRET` regex in `hook.py` covers `sk-*`, `gh[pousr]_*`, `xox[baprs]-*`, `AKIA*`, JWTs, `Bearer …`, PEM headers. Adding a shape: prefer high-specificity patterns — a false negative is worse than a false positive, but a too-generic alphabet (bare 52-char base32) is worse still.
5. **Flat files.** NDJSON events + `meta.json` per session under `~/.llmsnitch/sessions/`. Files `0600`, dirs `0700`. No SQLite, no daemon.
6. **Gate exit codes: `0 pass / 1 breach / 2 operational`.** Not inverted like some upstreams — do not "fix" this.

## Architecture

Two packages ship in the wheel: `llmsnitch` (18 modules) and
`fs_coil` (~30-module notify layer — scan, dep-audit and witness findings route through it; also provides rendering, monitoring, watcher, dashboard, deny-rules, history, and theming for TUI and patrol surfaces). Key subsystems: `ledger.py` / `digest.py` (read side, `.wayfinder/digest-outlet/map.md`); `notify.py` / `notifier.py` / `classify.py` (routing and classification); `render_*.py` + `report*.py` (display); `light_watcher.py` + `monitor.py` (patrol/watcher surfaces).

- `cli.py` — argparse-free dispatch. `hook <event>` is the hot path; everything else is human-facing.
- `hook.py` — reads one Claude Code hook payload from stdin, redacts, appends one NDJSON line. Also wired: `PostToolUseFailure`, `PermissionDenied`, `SubagentStop` (appends subagent usage; never rewrites meta — subagents race). On `Stop`, folds transcript usage into `meta.json`.
- `store.py` — the only module that touches disk. Append-only NDJSON; tolerates a truncated tail (in-progress sessions).
- `transcript.py` — token usage per model from the Claude Code transcript's own `usage` records (dedupes split lines, skips `<synthetic>`). Counts only, never prices: llmsnitch is a tripwire, not a meter.
- `gate.py` — pure `evaluate(cfg, summaries)` returning `(verdict, findings)`. Gates on tool-fail rate and health; there is no cost axis.
- `setup_cmd.py` — prints or writes the Claude Code hooks block. `--write` **refuses to run inside a Claude Code session** (`CLAUDECODE` env set): the monitored agent must not edit its own hook wiring. Snapshots `settings.json` first.
- `harness.py` / `ingest.py` — multi-harness support per `docs/harness-adapter-contract.md`: declarative registry + lazy ledger-first ingestion with cursors (codex is the first non-Claude harness, T106).
- `scan.py` / `scanrules.py` — the config-audit surface: rule-pack audit over agent config artifacts; findings route through `fs_coil.notify` as `scan_finding`.
- `intake.py` / `bulletin.py` / `depaudit.py` — the dep-audit surface (`docs/bulletin-spec.md`, .wayfinder/dep-audit): intake extraction from stored sessions, bulletin cache verify/match, and the assembly that gates criticality on `(malicious ∧ intake) ∨ (intake ∧ kev ∧ exercised)`; findings route as `depaudit_finding`. `bulletin.refresh()` fetches the rolling-release bulletin as a `curl` subprocess (`llmsnitch bulletin refresh`; the daily patrol also runs it at `REFRESH_DAYS` age) — the provider that publishes it is developed independently at `~/Repos/llmsnitch-bulletin`, out of this repo.
- `rules.py` / `recap.py` — read-side views over stored events: `rules` audits PreToolUse inputs against a house-rule pack (defaults + `[rule.<id>]` in the gate config; outcome paired by `tool_use_id`); `recap` summarizes a window (commits, pushes, PRs, writes outside cwd, subagents, breaches). Never write the store.
- `witness.py` — the hook-witness surface (`docs/witness-spec.md`): holds Claude Code's own Ledger against the store to find Unwitnessed work; feeds `show`/`recap` lines and the patrol; findings route as `unwitnessed_work`. Reads Ledger metadata only, never content.
- `patrol.py` — LaunchAgent plist print/`--write` for the daily unattended scan (`com.slav-it.llmsnitch-patrol`); `scan --patrol` stamps `meta.trigger` and `meta.patrol`, ends with a `patrol:` line.
- `__init__.py` — `__version__`, `build_id()` (source hash or `unknown`); verdicts add `partial — …` lines, same exit codes.

Data flow: Claude Code hook → `cli hook <event>` → `hook.handle` → `store.append_event` → NDJSON. On `Stop`, `transcript.usage_from_transcript` → `meta.json`. `list`/`show`/`check` re-read from disk — no cached counters to drift.

## Commands

```bash
python3 tests/all.py                 # the whole suite (24 files); stdlib runner, no pytest
python3 tests/test_llmsnitch.py       # any single test file still runs standalone
pip install -e .                       # dev install; entry point: llmsnitch
llmsnitch setup                        # print hooks block
llmsnitch setup --write                # install (from a plain terminal, not inside CC)
llmsnitch list [--since 2d] [--harness codex] | show <id-prefix> | check
llmsnitch scan --waive RULE_ID ARTIFACT --reason TEXT   # ARTIFACT may be a quoted fnmatch glob
llmsnitch ingest                       # sweep harness ledgers
llmsnitch recap [--since 12h] [ID]     # what agents did in a window
llmsnitch rules [--since 7d] [--list]  # house-rule breaches; exit 0/1/2
llmsnitch witness [--since Nh|Nd] [ID ...]  # Ledger vs hook record; exit 0/1/2
llmsnitch patrol [--write]             # daily scan LaunchAgent plist; --write installs it
llmsnitch depaudit [--waive ...]       # dep-audit; exit 0/1/2
llmsnitch bulletin refresh             # fetch bulletin now
LLMSNITCH_DIR=/tmp/foo llmsnitch …     # override base dir (used by tests)
fs-coil digest [--show|--full|--prune|--install-agent]   # daily digest of the notify ledger
fs-coil noise | prune --target notify | status           # ledger recall, retention, degraded flag
```

Run one test: there is no framework, just call it — `python3 -c "from tests.test_llmsnitch import test_hook_records_and_redacts as t; t()"`.

### Environment

- `LLMSNITCH_DIR` — override base dir `~/.llmsnitch` (test seam; also usable in production).
- `LLMSNITCH_NOTIFY_DIR`, `LLMSNITCH_HOT_STATE`, `LLMSNITCH_CONFIG` — test seams for the notify layer and config path; production never sets these.
- `CODEX_HOME` — relocates `~/.codex` for codex ingest.
- Patrol logs: `~/Library/Logs/llmsnitch/patrol.{out,err}`.

## House rules (from user global instructions and repo memory)

- **This repo is local-only.** Never add a remote, never suggest `git push` / GitHub / PRs. (Memory: `llmsnitch-git-local-only`.)
- **Never run `install.sh`.**
- **Never use `rm` / `rm -rf`.** Use `trash` (no fallback).
- Every notification design decision grounds on the map at `.wayfinder/map.md` (D01–D27) and the actionability test in `AGENTS.md` — Decision, Actor, Novelty.
