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
4. **Redaction happens before disk.** `_SECRET` and the `_scrub` extras in `hook.py` cover the vendor token shapes (sk-, gh[pousr]_, github_pat_, GitLab gl*-, Stripe, AWS AKIA/ASIA/ABIA/ACCA/ABSK, npm_, pypi-, hf_, Slack, Vault, Supabase, JWT incl. JWE, Bearer, PEM and PGP private keys), URL credentials, credential assignments and flags, SSN, and hook-only shapes; `hook.py` has the full list. Adding a shape: prefer high-specificity patterns — a false negative is worse than a false positive, but a too-generic alphabet (bare 52-char base32) is worse still. Tool input strings are cut at 2,000 characters after redaction (error text and denial reasons at 400); each cut is marked with the original length except the cases under known limits in `docs/vision-and-mission.md`.
5. **Flat files.** NDJSON events + `meta.json` per session under `~/.llmsnitch/sessions/`. Files `0600`, dirs `0700`. No SQLite, no daemon.
6. **Gate exit codes: `0 pass / 1 breach / 2 operational`.** Not inverted like some upstreams — do not "fix" this.

## Architecture

Two packages ship in the wheel: `llmsnitch` (19 modules incl. `__init__`) and `fs_coil` (~30-module notify layer: routing, rendering, monitoring, watcher, dashboard, history, theming; scan, dep-audit, witness, rules and check findings route through it). Key notify subsystems: `ledger.py` / `digest.py` (read side), `notify.py` / `notifier.py` / `classify.py` (routing).

- `cli.py` — argparse-free dispatch. `hook <event>` is the hot path; everything else is human-facing.
- `hook.py` — reads one Claude Code hook payload from stdin, redacts, appends one NDJSON line. Also wired: `PostToolUseFailure`, `PermissionDenied`, `SubagentStop` (never rewrites meta — subagents race). On `Stop`, folds transcript usage into `meta.json`. `clean_input` is the one way tool input reaches disk (hook and codex ingest).
- `store.py` — the only module that touches disk. Append-only NDJSON; tolerates a truncated tail.
- `transcript.py` — token counts per model from the transcript's `usage` records. Counts only, never prices: llmsnitch is a tripwire, not a meter.
- `gate.py` — pure `evaluate(cfg, summaries)` returning `(verdict, findings)`; tool-fail rate and health only, no cost axis. `patrol()` is the Patrol's fifth pass (`check`).
- `setup_cmd.py` — prints or writes the hooks block. `--write` **refuses to run inside a Claude Code session** (`CLAUDECODE` set): the monitored agent must not edit its own hook wiring.
- `harness.py` / `ingest.py` — multi-harness support per `docs/harness-adapter-contract.md`: declarative registry, lazy ledger-first ingestion with cursors carrying the adapter version. Codex has a per-call Record (adapter version 3): call rows, outcome from the exit marker, never output text.
- `scan.py` / `scanrules.py` — config-audit surface; findings route as `scan_finding`. Only NEW findings page.
- `intake.py` / `bulletin.py` / `depaudit.py` — dep-audit surface (`docs/bulletin-spec.md`); gates criticality on `(malicious ∧ intake) ∨ (intake ∧ kev ∧ exercised)`; routes as `depaudit_finding`.
- `rules.py` / `recap.py` — read-side views: `rules` audits PreToolUse inputs against a house-rule pack (defaults, including the upload rules, plus `[rule.<id>]` in the gate config; outcome paired by `tool_use_id`); `recap` summarizes a window. Never write the store.
- `witness.py` — hook-witness surface (`docs/witness-spec.md`): Ledger vs the store; routes as `unwitnessed_work`. Ledger metadata only.
- `journal.py` — `journal export` / `verify HEAD` (`docs/journal.md`): proves hook-recorded rows unchanged since an export, against a head held off this machine. Appends `journal.ndjson`; verify never writes; off the hot path.
- `patrol.py` — LaunchAgent plist print/`--write` for the daily `scan --patrol`: scan, depaudit, witness, rules, check; `scan --patrol` stamps `meta.trigger` and `meta.patrol` and ends with a `patrol:` line.
- `__init__.py` — `__version__`, `build_id()`; verdicts add `partial — …` lines, same exit codes.

Data flow: Claude Code hook → `cli hook <event>` → `hook.handle` → `store.append_event` → NDJSON. On `Stop`, `transcript.usage_from_transcript` → `meta.json`. `list`/`show`/`check` re-read from disk — no cached counters to drift.

## Commands

```bash
python3 tests/all.py                 # the whole suite (25 files); stdlib runner, no pytest
python3 tests/test_llmsnitch.py       # any single test file still runs standalone
pip install -e .                       # dev install; entry point: llmsnitch
llmsnitch setup [--write]              # print / install hooks block (--write from a plain terminal)
llmsnitch list [--since 2d] [--harness codex] | show <id-prefix> | check
llmsnitch scan --waive RULE_ID ARTIFACT --reason TEXT   # ARTIFACT may be a quoted fnmatch glob
llmsnitch ingest                       # sweep harness ledgers
llmsnitch recap [--since 12h] [ID]     # what agents did in a window
llmsnitch rules [--since 7d] [--list]  # house-rule breaches; exit 0/1/2
llmsnitch witness [--since Nh|Nd] [ID ...]  # Ledger vs hook record; exit 0/1/2
llmsnitch journal export | verify HEAD # seal / check the Record; verify exit 0/1/2
llmsnitch patrol [--write]             # daily scan LaunchAgent plist; --write installs it
llmsnitch depaudit [--waive ...]       # dep-audit; exit 0/1/2
llmsnitch bulletin refresh             # fetch bulletin now
fs-coil digest [--show|--full|--prune|--install-agent] | noise | prune --target notify | status
```

Run one test: there is no framework, just call it — `python3 -c "from tests.test_llmsnitch import test_hook_records_and_redacts as t; t()"`.

Environment seams (`LLMSNITCH_DIR`, `LLMSNITCH_NOTIFY_DIR`, `LLMSNITCH_HOT_STATE`, `LLMSNITCH_CONFIG`, `CODEX_HOME`) are listed in the README's Development section. Patrol logs: `~/Library/Logs/llmsnitch/patrol.{out,err}`.

## House rules (from user global instructions and repo memory)

- **This repo is local-only.** Never add a remote, never suggest `git push` / GitHub / PRs. (Memory: `llmsnitch-git-local-only`.)
- **Never run `install.sh`.**
- **Never use `rm` / `rm -rf`.** Use `trash` (no fallback).
- Every notification design decision grounds on the map at `.wayfinder/map.md` (D01–D27) and the actionability test in `AGENTS.md` — Decision, Actor, Novelty.
