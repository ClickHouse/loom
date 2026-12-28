# Shipping an index to another deployment

`loom code ship` runs on the Loom instance that indexes a repository and sends that index
to the Loom deployment that serves it, as a complete snapshot or as a delta from the
serving head, then follows it there until it is applied. The serving deployment holds the
repository as an entry another instance indexes
([`code.repo.add` with `indexer: external`](repositories.md#an-index-another-loom-instance-builds))
and needs `LOOM_CODE_PATHS_APPLY_ENABLED=true`. Nothing is cloned, fetched or parsed
there: its searches answer from the rows the indexer built.

## Run it

Run the command where the indexer's ingest pass runs, since it reads the entry's mirror,
with the serving deployment's token in `LOOM_SHIP_TOKEN`: a writer of the entry's
namespace there, whose org is the serving org. The token is never an argument.

```bash
export LOOM_SHIP_TOKEN=...   # a writer of code-widgets on the serving deployment
loom code ship --org acme --namespace code-widgets --to https://loom.example.com
```

| Flag                   | What it does                                                                                                                                                                                      |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--org`, `--namespace` | this instance's entry (default `LOOM_CODE_ORG`, `LOOM_CODE_NAMESPACE`); the serving entry has the same namespace name, since a chunk's id holds it                                                |
| `--to`                 | the serving deployment's address                                                                                                                                                                  |
| `--complete`           | send a complete snapshot even when a delta would do                                                                                                                                               |
| `--paths-file`         | repo-relative paths, one a line, sent beside the ones git names changed; with the serving entry at this instance's head, a delta of these paths and of those written since the last applied batch |
| `--spool`              | where a batch's parts are kept until it is applied, and the record of the last applied batch that a delta follows on from (default `var/code_ship`)                                               |

Schedule it after the ingest pass, for example every few minutes from a timer. Runs for
one entry and one serving deployment take the spool's lock in turn; a second run exits 75.
Keep the spool between runs: besides a batch on its way, it records the last batch the
serving deployment applied, which a delta follows on from.

## What one run does

1. Reads the serving entry with `code.paths_status` and no batch id. When its format
   version or its shape differs from this instance's entry, it prints both sides of each
   difference, with the `code.repo.add` field and the entry key or setting that sets each,
   and exits 2 before any part is cut. The shape is the repository, the namespace, the
   branch, `path_prefixes`, `exclude`, `embed_exclude`, `include_contrib`,
   `include_contrib_paths`, `exclude_generated` and `ignore_file`.
2. Finishes its own batch first when one waits in the spool: it uploads only the parts the
   serving deployment lacks and follows the batch.
3. Takes the entry's refresh lease, the one the ingest pass and a refresh hold while they
   index the entry
   ([who else holds it](../../operations/code-index-operations.md#steady-state)), waiting
   for it as long as an ingest pass may hold it, with a `waiting` line naming the holder;
   reads the rows of each path the shipment holds in rounds of 100 paths from the eight
   index tables, and writes the shipment to the spool. When this instance's head moved while
   the rows were read, it reads them once more, then exits 75.
4. Cuts the shipment into parts of up to 4 MiB, outside the lease, uploads them part 0
   first with `code.paths_ingest`, and reads the batch's status every 15 seconds until it
   is applied or failed, for up to an hour. Once it is applied, the spool records its batch
   id and the time its rows were read.

A delta that the serving deployment fails is followed in the same run by one complete
snapshot. A complete snapshot that fails ends the run with exit 2.

## A complete snapshot or a delta

A run sends a complete snapshot when one of these holds, and a delta otherwise:

- `--complete` was given;
- the serving entry has no head yet;
- the serving entry's rows are at other extractor stamps or row-shaping settings than this
  instance builds with: a delta applies only at the recorded ones
  ([the apply](../../operations/code-index-operations.md#the-apply-of-a-shipped-index));
- the serving entry's newest batch failed;
- the batch the serving entry applied last (`index_shipment` in `code.paths_status`) is not
  the one the spool records: the first run, a new spool, or a batch from another sender
  applied since;
- the serving head is not this instance's head or one of its first-parent ancestors, such
  as a commit of a merged side branch or a commit this instance does not have.

A delta holds the paths `git diff --name-status` names between the serving head and this
instance's head and the paths of `--paths-file`, each inside the entry's prefixes and
excludes. It also holds every path with a row written since the recorded batch's rows were
read: the ingest pass rewrites rows that no commit names, such as a dependent file it
re-extracts, a path the rules at the head now refuse, or a heal. A row's write time is taken
when the row is built. A writer inserts a round's rows when the round ends: the ingest pass,
`loom code backfill` and `loom code reconcile --heal`, the pass even when the supervisor
cancels it at `LOOM_CODE_INGEST_MAX_PASS_SECONDS`. Each of them holds the entry's refresh
lease from the build to the insert, and the read takes that lease. The embed writers,
`code_embed_recovery` and `loom code backfill --phase embed`, hold none: they stamp each row
when its embed call returns and insert a page's rows after its last call. In Postgres mode
only a path written within five minutes before the read, a margin for clock skew, is sent
again, so an embed page that takes longer can insert rows the next deltas skip. Under
ClickHouse alone a path written within twice `LOOM_CODE_INGEST_MAX_PASS_SECONDS` (30 minutes
by default) before a read is sent again by the next delta, which covers an embed page
shorter than that and a pass of an earlier build, which takes no lease there. A run with
`--complete` sends rows the deltas skipped. A path this instance no longer holds is sent as
deleted. With the serving entry at this instance's head and nothing written or listed since,
the run sends nothing and exits 0.

## Exit codes and output

| Exit | Meaning                                                                |
| ---- | ---------------------------------------------------------------------- |
| 0    | the shipment is applied, or the serving entry is current               |
| 75   | try again later; a batch left in the spool is finished by the next run |
| 2    | refused; the reason is on standard error                               |

A run exits 75 while this instance's entry is not settled (it has no head yet, a heal of its
rows is recorded, or its extractor stamps are not this build's), when the entry's refresh
lease stays held past the wait of step 3 (the message names the holder), while a batch it
did not send holds every part and waits to be applied on the serving entry, when the
repository registry could not be read, when this instance's Postgres does not answer (under
the Postgres authority, at the start of the run or for the lease), and when this instance's
ClickHouse is unreachable, busy or runs a statement past its deadline, or git fails. It
exits 75 too when the serving deployment stays busy or unreachable after five sends of one
call, when its batch is gone or takes no more parts (a 404, `BATCH_CONFLICT` or
`BATCH_NOT_STARTED`; the spool is cleared and the next run cuts a new batch), and when a
batch is not applied within the hour. A call is sent again after the `retry_after_s` the
answer names, up to 300 seconds, or after 5 seconds, when its error is `retryable`
([the error envelope](../../reference/errors.md#the-error-envelope-over-http)), and when no
Loom error came: no answer, or a 408, 429, 502, 503 or 504 status.

A run exits 2 when the token is missing or refused, when `--to` is not an address the CLI
sends to, when a line of `--paths-file` is not a repository-relative path (no leading `./`
or `/`, no empty, `.` or `..` segment), when the entry is not configured here or its mirror
is not on this host, when the spool cannot be written, on a shape or format difference, on
`INDEXER_MISMATCH` at part 0 (the spool is cleared), on any other refusal of the serving
deployment, when the shipment needs more than 16,384 parts and when a complete snapshot
fails.

Each step and each change of a batch's state is one JSON line on standard output:

| `event`    | Fields                                                                                                         |
| ---------- | -------------------------------------------------------------------------------------------------------------- |
| `resumed`  | `batch_id`, `complete`: a batch from the spool is being finished                                               |
| `waiting`  | `lease`, `holder`: the run waits for the entry's refresh lease, which `holder` holds                           |
| `cut`      | `batch_id`, `complete`, `commit_sha`, `base_sha`, `paths`, `parts`, `why` (the reason for a complete snapshot) |
| `uploaded` | `batch_id`, `parts`: the parts sent in one round                                                               |
| `batch`    | `batch_id`, `status`, `paths`, `paths_applied`, `commit_sha`, `error`                                          |
| `current`  | `commit_sha`: the serving entry is at this instance's head                                                     |

## Related

- [Shipped index uploads](../../operations/code-index-operations.md#shipped-index-uploads):
  what `code.paths_ingest` takes and refuses.
- [The apply of a shipped index](../../operations/code-index-operations.md#the-apply-of-a-shipped-index).
- [Freshness of a shipped index](freshness.md#an-index-another-loom-instance-ships).
