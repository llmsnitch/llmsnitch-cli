# llmsnitch

See what your AI coding agent actually did. llmsnitch records every tool
call your agent makes — what ran, what failed, what it touched — into plain
local files you own. Nothing to sign into, nothing leaves your machine.

- **Zero network code.** No telemetry, no phone-home — a test greps the
  package and fails the build if a network import ever appears.
- **Secrets never reach disk.** API keys, vendor tokens (GitHub, GitLab,
  Stripe, AWS, npm, PyPI, Slack, and more), JWTs, private keys, passwords in
  URLs and credential flags are redacted at capture time. Tool input strings
  are cut at 2,000 characters (error text and denial reasons at 400), and each
  cut is marked with the original length, except a few cases listed in
  `docs/vision-and-mission.md`.
- **Plain files.** NDJSON under `~/.llmsnitch/`, readable with the CLI or
  any text tool. No database, no daemon.
- **Zero dependencies.** Stdlib-only Python 3.9+.

## Install

From a clone of this repo:

```bash
# with uv
uv tool install .

# or with pip in a virtualenv
python3 -m venv .venv && source .venv/bin/activate
pip install .
```

## Set up

```bash
llmsnitch setup          # preview the Claude Code hooks block
llmsnitch setup --write  # install it (snapshots settings.json first)
```

Run `setup --write` from a plain terminal, not from inside a Claude Code
session. Start a new agent session and it's recording.

Upgrading? Re-run `llmsnitch setup --write`: newer versions also record tool
failures, permission denials, and subagent activity. `llmsnitch check` says so
until the hooks are complete.

## Use

```bash
llmsnitch list             # sessions: tools, errors, health
llmsnitch show <id>        # one session in detail (any unique id prefix)
llmsnitch check            # gate: exit 0 pass / 1 breach / 2 error
llmsnitch scan             # audit agent configs for risky artifacts
llmsnitch ingest           # pull in non-Claude harnesses (codex, ...)
llmsnitch patrol           # print/--write the daily-scan LaunchAgent
llmsnitch recap            # what your agents did in the last 12h (--since 3d, or an id)
llmsnitch rules            # house-rule breaches in the last 7d: exit 0 / 1 breach / 2
llmsnitch witness          # Claude Code work the hook never saw, last 7d: exit 0 / 1 / 2
llmsnitch journal export   # seal the Record and print a head to keep off this machine
llmsnitch journal verify <head>  # prove the Record unchanged since that export: exit 0 / 1 / 2
```

`llmsnitch check` also runs inside the daily Patrol: a session that ended
since the previous Patrol and breaches the gate is reported once, even if you
never run `check` yourself.

A companion CLI, `fs-coil`, reads the notification ledger:

```bash
fs-coil digest --show      # print today's digest
fs-coil noise              # recall notifications, grouped
fs-coil status             # watcher health
```

The daily digest lands in `~/Library/Logs/llmsnitch/notify/`.

## Configure

Thresholds live in `~/.config/llmsnitch/config`:

```ini
[gate]
max_tool_fail_rate = 15    # percent
health_floor = 70          # health = max(0, 100 - 3*fail_rate)
range = latest             # latest | today | all

[scan]
discover_roots = ~:~/Library/Application Support  # colon-separated roots the scan probes for agent homes
```

## House rules

`llmsnitch rules` checks every recorded tool call against a rule pack —
built-ins flag `--no-verify`, force pushes, `reset --hard`, `rm -rf`, `sudo`,
`curl | sh`, keychain reads, `--dangerously-skip-permissions`, and sending a
local file to a remote (`curl -T`, `scp`, `nc` and similar; high severity when
the file is a key or credential file, low otherwise). Each breach
shows whether the command ran, failed, or was denied. Add your own in the same
config file (`llmsnitch rules --list` shows the effective set):

```ini
[rule.stash-pop]
pattern = git\s+stash\s+pop
severity = low
why = the stash stack is shared across worktrees

[rules]
disable = sudo
```

`severity` is low, medium, or high; a medium or high breach that ran makes
`llmsnitch rules` exit 1.

Codex sessions are recorded per call from the codex Ledger, so `rules`,
`recap` and `check` cover them: a codex `git push --force` is flagged like a
Claude one. An outcome comes only from the exit marker in the Ledger's output
header; output text is never stored. A codex call with no recognised exit
marker (`update_plan`, agent tools, a shell still running) has a call row and
no outcome row: `show` leaves it out of its "by tool" line and call count, and
`rules` reports its breaches with outcome `unknown`, which counts as
actionable (exit 1). Commands a codex script builds at run time are not seen.
The first `list`, `show`, `check` or `ingest` after upgrading rebuilds existing
codex sessions in place (operator decision, 2026-12-06). See
`docs/harness-adapter-contract.md` and the Codex limits in
`docs/vision-and-mission.md`.

## What a verdict says about itself

`llmsnitch --version` prints the version and a build identifier: a hash of
the installed source, so two installs with the same version number but
different code read differently. The same build appears on the `check`,
`rules`, `witness`, `scan` and `depaudit` summaries and in a session's
`show`. If the installed source cannot be read in full (a dangling symlink,
an unreadable file), the build reads "build unknown" and nothing else about
the command changes. Anything recorded before builds were stamped reads
"build not recorded" in `show`.

A verdict that could not see everything says so on a `partial — ...` line:
which kind of record (failures, permission denials, call ids) is missing, as
`partial — no failures recorded before 2026-10-23` or, when the Record holds
none at all, `partial — no call ids recorded`. The dated line appears only
when the verdict's window holds hook-recorded rows from an earlier day than
that date; the undated line only when the window holds any hook-recorded
row. A counter that is zero in every
session of a harness prints "not observed" instead of 0. A partial verdict
keeps its exit code; the line is there so you do not read a pass as more than
it was. Cut strings get the same treatment: `rules` and `recap` say when older
rows may have been cut without a mark, and `rules` says how many calls had an
input cut, so text past the stored part was not checked.

The daily Patrol (`scan --patrol`) ends its log with one line, for example
`patrol: build 3f9a1c07d2be, scan=0 depaudit=0 witness=0 rules=0 check=0, exit 0`.
A pass that did not run is absent from the line. The same fields are stored
as `patrol` in that scan's `meta.json`. The Patrol raises a scan finding only
the first time it is new; a finding you already know stays in `scan --report`
and the digest.

## Proving the Record was not edited

An agent runs as you, so it can edit anything in `~/.llmsnitch`. The journal
gives you a proof it cannot forge: `llmsnitch journal export` prints a short
head; you copy it to paper or a phone, off this machine. Later,
`llmsnitch journal verify <head>` says `[OK]` only if every hook-recorded row
that existed at the export is unchanged, and `[ALTERED]` if one was edited,
cut, or removed. It covers rows written by the hook, not ingested sessions
or `meta.json`, and proves nothing before your first export. Read
`docs/journal.md` before you rely on it.

## Development

```bash
python3 tests/all.py
```

Environment variables that move where llmsnitch reads and writes:

- `LLMSNITCH_DIR` — base directory instead of `~/.llmsnitch` (a test seam,
  also usable in production).
- `LLMSNITCH_NOTIFY_DIR`, `LLMSNITCH_HOT_STATE`, `LLMSNITCH_CONFIG` — test
  seams for the notify layer and its config path; production never sets them.
  The gate config path is fixed at `~/.config/llmsnitch/config`;
  `LLMSNITCH_CONFIG` redirects only the notify layer.
- `CODEX_HOME` — relocates `~/.codex` for codex ingest.

## License

MIT. Reimplements ideas from
[Siddhant-K-code/agent-trace](https://github.com/Siddhant-K-code/agent-trace),
[luoyuctl/agenttrace](https://github.com/luoyuctl/agenttrace), and
[tensorstax/agenttrace](https://github.com/tensorstax/agenttrace) —
acknowledged as prior art, no code copied.
