# Journal: prove the Record unchanged since an export

`llmsnitch journal export` and `llmsnitch journal verify` let you prove that
hook-recorded rows were not edited after a moment you chose. The proof rests
on one value you keep **off this machine**: the head.

## Threat model

An agent runs as your user, so it can rewrite anything in `~/.llmsnitch`:
edit a line in `sessions/<id>/events.ndjson`, delete or reorder lines, cut off
the tail, swap a file, or replace the whole store with a self-consistent
forgery. Anything kept on this machine — a hash chain, a journal, a key, a
flag — can be rewritten or reused by that same agent. The one thing it cannot
rewrite is a value you hold elsewhere. So every export prints a short head;
you copy it to paper or a phone, and later `verify` checks the Record against
it. Without the head held off the machine, a journal proves nothing.

## Workflow

1. **When to export:** at the end of a working day, and before you review or
   cite an agent's work.
2. **Run** `llmsnitch journal export` from your own terminal.
3. **Copy the head off this machine:** on paper, or into a phone note that
   does not sync back to this Mac. iCloud Notes and Messages are writable from
   this Mac as your user — a head kept there is as rewritable as the store.
4. **Later, verify:** `llmsnitch journal verify <head>`. Only your newest head
   matters: it also vouches for every earlier export.

### Export

```
$ llmsnitch journal export
journal: export 2 written to /Users/you/.llmsnitch/journal.ndjson, build be03b3c8d30f
covered: 142 hook-recorded session file(s), 36,612,108 bytes, as of 2026-11-18 18:05
not covered: 160 ingested session(s), 0 session(s) without events, every meta.json and every other store file
head: 0a08-a473-df84-57b6-7cf6-4490
Copy the head off this machine now (phone or paper). A copy kept on this machine proves nothing: whatever can edit the Record can edit it too.
Later: llmsnitch journal verify 0a08-a473-df84-57b6-7cf6-4490
```

Export appends one line to `~/.llmsnitch/journal.ndjson` (0600, in the 0700
store): for every hook-recorded `sessions/<id>/events.ndjson`, its byte length
and the SHA-256 of those bytes, plus the build, the time and a fresh random
salt. The digest is of the whole file as stored, which is already redacted
and cut; it is a file digest, not a hash of any one string, and nothing cut
away or redacted is hashed. A file that holds only one short, guessable row
can still be confirmed by its digest. Each line is chained to the one before. Export never touches the hook
hot path; capture is exactly as fast as before. It refuses (exit 2) to append
to a journal whose last line is cut off or holds any entry not shaped exactly
as export writes it (no head chained after it could verify), and to seal a
session file larger than 4 GiB (the largest seen is a few MB; a bigger one is
worth a look). Files are hashed in 1 MiB pieces, never read whole. Two exports
at once are serialised by a lock.

### Verify

```
$ llmsnitch journal verify 0a08-a473-df84-57b6-7cf6-4490
journal verify: build be03b3c8d30f
[OK] head 0a08-a473-df84-57b6-7cf6-4490 is export 2 of 2 (2026-11-18 18:05): 142 covered file(s) in 2 export(s) still start with the recorded bytes
not covered by this head:
  - rows appended after the export (3 covered file(s) have grown since)
  - 2 session(s) with no covered file: created after the export, or without events
  - 160 ingested session(s): rewritten by every ingest sweep, never covered
  - meta.json files and every other file in the store
  - anything changed before export 1 (2026-11-17 18:40): an export proves "unchanged since", nothing earlier
  - rows written while an agent controlled capture, and anything done as root or by you
```

The head may be typed in upper or lower case, with hyphens, spaces or no
separators. Verify never writes to the store.

An altered Record looks like this:

```
[ALTERED] sessions/abc123/events.ndjson: shorter than at export 1 (8 of 254 bytes)
[ALTERED] 1 of 142 covered file(s) no longer match head 0a08-a473-df84-57b6-7cf6-4490 (export 2, 2026-11-18 18:05)
```

Per file it says `missing`, `shorter than at export N` or `first N bytes
differ from export N`, naming the export the file contradicts.

## What each result means

| Result | Exit | Meaning | What to do |
|---|---|---|---|
| `[OK]` | exit 0 | Every covered row is proven unchanged since that export. | Cite those rows as proven, and only those rows. |
| `[ALTERED]` | exit 1 | A covered file was edited, cut, reordered, replaced with different bytes, removed, or its session directory renamed (it reads `missing`); or no export in the journal has your head (journal edited or its last line cut, store replaced); or the journal is gone. | Stop citing the Record from that export. Open the named sessions with `llmsnitch show <id>`, run `llmsnitch witness`, and find which agent ran since the export with `llmsnitch list --since <window>`. |
| `[ERROR]` | exit 2 | Verify could not judge: the head is malformed or failed its check group (a copying error, not tampering), the journal or a covered file is unreadable, or an entry in the chain up to your head is unreadable (`journal entry N unreadable`). | Recheck your copy of the head, or the store path (`LLMSNITCH_DIR`) and file permissions. |

Exit codes follow the house convention: exit 0 pass, exit 1 altered, exit 2
operational.

## What is not covered

Every verify run prints this list, whatever the result:

- **Rows appended after the export.** Sessions keep growing; verify checks
  only that each covered file still *starts with* the recorded bytes.
- **Sessions created after the export**, and session directories without an
  events file.
- **Ledger-ingested sessions** (`codex-…` and any other harness in the
  registry): every ingest sweep rewrites them whole, so they can never be
  covered by a prefix. The test is the session's name, so a hook-recorded
  session whose id starts with a harness name and a hyphen is never covered
  either.
- **`meta.json`** (rewritten at every Stop) and every other file in the store
  (scans, waivers, the notify ledger, the bulletin cache).
- **Anything changed before the first export.** An export proves "unchanged
  since", nothing earlier: it does not prove a row was true when written.
  That includes an edit to `meta.json` before an export, which can drop a
  session from that export, and a FIFO or directory put in place of an
  `events.ndjson` before an export, which the export counts as a session
  without events (earlier heads still read it as `missing`).
- **A file replaced by one with the same bytes** (a new inode, or a symlink
  to identical content). The Record is unchanged, so nothing is reported.
- **Rows written while an agent controlled capture** (for example after it
  rewired the hooks — witness and the settings drift check own that), and
  **anything done as root or by you**.

## The head

24 hex digits in six groups of four, e.g. `7f47-4880-a906-a2d2-e7ab-7f63`.
The first 20 digits are the first 80 bits of the chained SHA-256 at that
export; the last group is a check (the first four hex digits of SHA-256 of
those 80 bits), so a mistyped digit reads as "recheck your copy" (exit 2), not
as tampering.

**Why 80 bits suffice.** After you copy a head, a forger must produce a
journal whose recomputed chain contains a head matching your 80 bits — a
search against a fixed target, about 2⁸⁰ SHA-256 evaluations whatever it
controls; at 10¹⁰ hashes/s per GPU that is millions of GPU-years. The cheaper
birthday attack (2⁴⁰) would need two colliding entries prepared *before* the
export, and each entry carries a 128-bit salt drawn at export time. File
digests inside an entry are full 256-bit SHA-256, so an edited file cannot
keep its digest.

## Deleting sessions, and starting a new journal

The journal depends on hook-written session files only ever growing. If you
delete or prune sessions yourself, every earlier head will fail with
`[ALTERED] … missing`. To start over:

```
trash ~/.llmsnitch/journal.ndjson
llmsnitch journal export
```

Then discard every old head. This starts a new trust anchor: nothing before
the new export 1 is proven.

Verify cannot tell tampering from your own deletion or pruning: both read as
`[ALTERED] … missing`.

**A junk line in the journal.** A same-user agent can append a junk line to
`journal.ndjson`. The next export then refuses ("entry N is unreadable"), and
a well-formed fake entry can make later heads read `[ALTERED]`. Neither can
make a head you already hold read `[OK]` when it should not. If this happens,
you do not have to start a new journal: verify reads only the lines up to the
export your head names, so cutting the junk off the end of `journal.ndjson`
keeps every earlier head valid. Cut only lines after the last export whose
head you hold; a line before it is part of that head's chain.

A FIFO planted in place of the journal or of a covered file reads as
`[ALTERED]` with the message `gone` or `missing`, not "replaced by something
that is not a file". The verdict is deliberate; only the wording is loose.
Export refuses instead (exit 2): onto a journal that is a FIFO or a directory
(`is not a regular file`, `Is a directory`), and when a covered file is over
4 GiB (`file too large`). A refused first export leaves an empty
`journal.ndjson` behind; the next export writes export 1 into it.
