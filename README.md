# llmsnitch

See what your AI coding agent actually did. llmsnitch records every tool
call your agent makes — what ran, what failed, what it touched — into plain
local files you own. Nothing to sign into, nothing leaves your machine.

- **Zero network code.** No telemetry, no phone-home — a test greps the
  package and fails the build if a network import ever appears.
- **Secrets never reach disk.** API keys, tokens, and JWTs are redacted at
  capture time.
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
```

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
`curl | sh`, keychain reads, and `--dangerously-skip-permissions`. Each breach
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
it was.

The daily Patrol (`scan --patrol`) ends its log with one line, for example
`patrol: build 3f9a1c07d2be, scan=0 depaudit=0 witness=0 rules=0, exit 0`.
A pass that did not run is absent from the line. The same fields are stored
as `patrol` in that scan's `meta.json`.

## Development

```bash
python3 tests/all.py
```

## License

MIT. Reimplements ideas from
[Siddhant-K-code/agent-trace](https://github.com/Siddhant-K-code/agent-trace),
[luoyuctl/agenttrace](https://github.com/luoyuctl/agenttrace), and
[tensorstax/agenttrace](https://github.com/tensorstax/agenttrace) —
acknowledged as prior art, no code copied.
