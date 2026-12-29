# Measure one issue-fix client session

`bench/client_receipts.py` reads JSONL on standard input and writes one receipt
on standard output. Pipe the stdout of a dedicated benchmark client into it.
The collector starts no client, calls no provider and never looks for saved
sessions. Use a separate, disposable checkout per attempt. Start the client
in its root. Keep the checkout at the task's commit until the pipe closes.
The collector needs the local Git objects and checks local reads against the
working tree as the events arrive.

Use `stream-json` for a verbose print session with `--output-format stream-json`.
Pass `--include-hook-events` to the collector only when the client also ran
with that flag. Use `exec-json` for one `exec --json` turn. Send client stderr
elsewhere. Keep a failed attempt's receipt even if the client exits nonzero.
For example, with a benchmark runner writing to a named pipe:

```bash
umask 077
PYTHONPATH=$PWD .venv/bin/python bench/client_receipts.py stream-json controls.json "$checkout" \
  --include-hook-events < "$pipe" >> receipts.jsonl
PYTHONPATH=$PWD .venv/bin/python bench/client_receipts.py exec-json controls.json "$checkout" \
  < "$pipe" >> receipts.jsonl
```

## Controls

Use one control file per attempt. Replace `revision` with the full output
of `git rev-parse HEAD` in the checkout. Use opaque labels for task, client
and version, model, instructions and oracle. Set the task flags before the run.
Use a different client label for each client build and format. For a comparator,
supply its observed tool prefix in `tool_prefix`. Supply `namespace` and `repo`
privately if they appear in calls or results. They must match when present.

```json
{
  "task": "cart",
  "arm": "C",
  "repetition": 1,
  "revision": "FULL_COMMIT",
  "model": "m",
  "client": "c",
  "cache_policy": "isolated",
  "instructions": "i",
  "oracle": "o",
  "version": "v",
  "long": false,
  "multi_file": true,
  "known_site": true,
  "resolved": null
}
```

Join the grader's `resolved` by task, repetition and arm. Leave it null for
an ungraded attempt. Use that same key for measured `wall_seconds` if the
client omits duration, `first_correct_seconds` from a timed oracle match,
and `server_dollars` from the server's ledger. Keep schema and hook token
estimates separate. The collector keeps control labels and tool and plugin
names. Keep credentials and prose out of those labels. Session ids, paths,
commands, message text, arguments and replies stay out of the receipt.
File and blob numbers are aliases valid only within one receipt.

## What the receipt measures

- `stream-json` records the initial listing and plugins, calls, distinct
  assistant message ids, terminal token categories, duration and total
  client dollars. The total includes any children covered by the client.
  Each successful prompt hook with a recognized pointer block contributes
  its location bullets, including file pointers with a zero line placeholder.
  Other hooks are marked `other`. A missing hook
  stream or an unfinished hook leaves pointer counts unknown.
- `exec-json` counts completed and pending calls once by id. It subtracts
  cached input from total input and takes output once. A turn is not a
  provider request. Missing request counts, prices, cache writes, hooks,
  listings and plugins stay null. Use the actual server and tool names in
  `mcp__SERVER__TOOL` form for comparisons.
- `spans` records inline client results. It cannot prove what a provider
  received or whether the model used it. A source span requires a matching
  revision and lines in a tracked UTF-8 file of at most 4 MiB. A budgeted
  edit uses its verified file commit and displayed definition window. A
  range read uses each returned window. Requested and omitted ranges do
  not count. Each retained test, forwarding caller or related source excerpt needs its own matching file commit. A location without an excerpt adds no source lines.
  Search results can also carry numbered lines. Each counts only if it matches
  a whole line after trimming whitespace. Clipped or unnumbered snippets leave
  coverage incomplete. A read that reports an unavailable, unindexed or
  out-of-range result can still deliver other ranges.
- `rereads` counts a local read once if it overlaps earlier delivered
  source. Supported local results are numbered `Read` output, a literal
  single-file `cat` or `sed -n` line range. A native `Read` can number the
  empty field after a final newline. The collector excludes that extra row
  only when the preceding lines match the end of the Git blob exactly.
  A pointer alone is no source delivery. Compaction and edits clear earlier
  deliveries. Changed files, ambiguous parallel reads, failed or unsupported
  shell commands and spills make coverage incomplete. Inspect `unknown_spans`
  and leave `rereads` null in that case. Zero is meaningful for a complete no-call stream.
- A cut stream keeps any observed price and reports `stream_complete: false`.
  Mixing sessions or appending a second terminal result is an error.

Run the offline checks with `.venv/bin/python -m pytest -q bench/test_client_receipts.py`.

## Repeated navigation during localization

Pass `--navigation` to `bench/agent_localization_ab.py` for a localization
comparison on pinned checkouts. The runner pins the commit before invoking the
client and checks the original tool results after stopping the timer. This
option uses the same calls and prompts as the ordinary run.

The per-attempt `navigation` object counts native `Read` and `Grep` calls.
Its `overlap` counts each such call once if it returned at least one line
already delivered by an index tool since the last reset. A grep content
reply must contain at most 32 lines in `path:line:text` form. File lists and
counts deliver no source. Check numbered definitions, related bodies and flow
windows against the exact Git lines. Signatures and omitted lines alone earn
no credit. A repeated line can be necessary for editing.

For direct caller, callee and impact reads and for call, reachability and
unused checks, a location alone delivers no source. A dynamic dispatch
snippet counts only when it matches the entire Git line, including indentation.
A flow can show this line outside its numbered windows. Its owner must match
a definition or frontier entry at the pinned revision. A clipped snippet,
an unrecognized graph reply or an ambiguous source scope leaves overlap unknown.

An ordinary symbol, edit or graph reply can omit the index head. In this localization
mode, `checkout_only` marks a comparison based on exact source text and
coordinates in the pinned checkout. This checks overlap without certifying
the index revision. A conflicting stamp still invalidates coverage. The
ordinary issue-fix collector continues to require revision evidence.

The separate navigation summary keeps failed attempts. It sums observed turns,
new input, cache creation, cache reads, output and client dollars by arm.
A missing measurement leaves its total null. Compare the number of verified
attempts with the number attempted. Missing evidence, uncertain order,
compaction during a read or unrecognized source makes the overlap total
unknown. The costing excludes service charges. These counters can explain
changes in an observed bill. They cannot assign a price to one repeated line.

## Inspect repeated reads across resumed turns

For a diagnostic run, concatenate the native streams in order. Each resumed
invocation must supply its own initialization with the same native session
or thread identifier and run against the same checkout and revision. Keep
each attempt separate. Pipe one conversation to the collector with
`--turns` and the same controls as above. The collector reads standard input.

```bash
PYTHONPATH=$PWD .venv/bin/python bench/client_receipts.py exec-json controls.json "$checkout" --turns
```

The result lists the observed tokens, cache categories and tool events per
turn. `prior_turn_rereads` counts local reads overlapping source delivered
by code tools on earlier turns. `same_turn_rereads` counts those overlapping
source from the current turn. A read can qualify for both. `rereads` counts it
once. `local_repeats` counts local reads overlapping a previous local read
in this turn or an earlier one. It can count a read even when no code tool
ran. A file change, permission reset or compaction clears visible ranges.
Unknown source coverage or an incomplete turn makes repeat counts unknown
from that turn onward. Session identifiers and source text stay out of the
report.

To count automatic lookup decisions, give one disposable session its own
private temporary directory. Run the client with `LOOM_PROMPT_PLAN=compact`
and `LOOM_PROMPT_RECEIPTS=on`. Set `LOOM_PROMPT_REUSE=on` to allow verified
read reuse. Use the same `TMPDIR` on each turn and add
`--prompt-receipt-dir "$TMPDIR"` to the collector command above. The hook
writes a small private file named with a hash of the native session ID.
Keep it local and remove the disposable directory after collection.

`prompt_plan` reports routes, outcomes, pointer bytes and the number of
prompts classified as a read or recheck. `automatic_lookups_suppressed`
counts bare edits where the hook verified an inline read and skipped a
location lookup. The counts describe hook decisions. They cannot establish
model visibility, prevented tool calls or billing savings. The whole field
is null unless the client and session match and the collector finds one
valid record per completed turn. Off-record prompts, an incomplete stream
or a full receipt file can leave counts unknown.

A resumed client may report cumulative usage. Keep `reported_dollars` and
token counts separate by turn until provider records confirm their scope.
An overlap does not establish why the read occurred. Check client requirements
before calling it avoidable. The single-attempt collector and billing
comparison still require one terminal result per attempt.
