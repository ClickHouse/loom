# Governance journal

A removal takes served rows out of a table that can hold memory content, at a caller's
request: a delete, a clear, a redaction, a source, collection or namespace removal, an
erasure, a background retirement. Each one writes a restrictive record to the governance
outbox before its first write, so a restore to a point after the record can take the
same rows out again. This page covers the write rule, the outbox, the quorum writes, the
three classes of delete path, the shape with no journal store, and what an erasure leaves
in the outbox. The code is `server/core/governance_journal.py`; the table of paths is
generated in the [governance journal reference](../reference/governance-journal.md).

## The write rule

A removal runs inside `governance_journal.removal(path, ...)`:

1. Its record goes to the outbox first. When the write fails, the removal is refused
   with `BACKEND_UNAVAILABLE` and `reason: "governance_outbox_unavailable"`, which is
   retryable, and nothing is removed.
2. Its ClickHouse writes then run inside `ch.quorum_writes()` ([quorum
   writes](#quorum-writes)).
3. Under the Postgres memory authority, a removal whose head commits in Postgres
   (`memory.delete`, `memory.delete_version`, `memory.clear`, `knowledge.delete`,
   `knowledge.bulk_delete` and the source side of `knowledge.move`) writes its record in
   the head's own transaction (`commit_pending`, called by `pg_memory.commit_versions`
   and `pg_documents.commit`), so the removal and its record commit together. When the
   block ends with no such commit, or raises after it, the record is written on the way
   out. A row per record id is kept, so a record written twice is stored once. A failed
   write on the way out never hides the block's own error.

A record body holds ids, offsets, filters and org-salted person hashes, never memory or
document text: `canonical` refuses a `content`, `text`, `title`, `summary`, `query` or
`prompt` key at any depth, a list of more than 500 items and a body over 16 KB. A removal
over a long list writes one record per page of 200 ids (`paged`). A document is named by
the SHA-256 of its address. A free-text value, an erasure's scope or a blacklist pattern,
is recorded as given up to 4 KB of JSON, else by its SHA-256 and length (`text_field`):
the erasure ledger and the pattern's row keep the whole text. An erasure's record has the
id `uuid5(OUTBOX_NS, "erasure:" + erasure_id)`, the same for every run of its saga.

`committed_at` is the store's clock, never the server's: ClickHouse's `now64(6)` or
Postgres's `clock_timestamp()`.

## The outbox

The outbox follows the memory authority, whatever table a removal touches:

| Memory authority | Outbox                                                                 |
| ---------------- | ---------------------------------------------------------------------- |
| ClickHouse       | `loom.governance_outbox`, a `MergeTree` by `(committed_at, record_id)` |
| Postgres         | Postgres `loom.governance_outbox`, keyed by `(org, record_id)`         |

The ClickHouse table is partitioned by day and takes no TTL, mutation or lightweight
delete, so rows leave only as whole day partitions; an org's deletion keeps its rows.
Nothing reads or drops outbox rows yet. The default store (`''`) is on wherever originals
go to the document bucket or Postgres holds live memory, so those deployments write rows
from the upgrade on, with nothing set: one row per removal (one per page of 200 ids), of
some 200 bytes plus a body of ids, usually under 1 KB. A deployment that serves ten
removals a second adds under a million rows, a few hundred MB before compression, a day.

`record_id`, `kind`, `effect` (`restrictive` for a removal), `filed_on` (`namespace`,
`org` or `deployment`), `change_id` (the request id), `actor` and the identity columns
`agent`, `user_id` and `session_id` sit beside `body`.

## Quorum writes

Inside `ch.quorum_writes()`:

- Each insert is a quorum insert: `insert_quorum = 'auto'`,
  `insert_quorum_parallel = 1` and `insert_quorum_timeout = 35000`, unless its caller set
  its own `insert_quorum`. The wait ends past Keeper's default session timeout, by when a
  replica that died without a clean shutdown has lost its active node. Parallel quorum
  inserts let two removals write one table at once.
- An insert refused with `TOO_FEW_LIVE_REPLICAS` (285), `UNKNOWN_STATUS_OF_INSERT` (319) or
  `TIMEOUT_EXCEEDED` (159) is retried once with `insert_quorum` set to the active replica
  count `system.replicas` reports, the same block under the same deduplication token. A
  second failure raises.
- A mutation sent with `mutations_sync = 2` that raises `UNFINISHED` (341) because some
  replicas are inactive answers as done: every active replica applied it, and the
  replicated log carries it to the inactive one when it returns. One warning per table a
  minute names the table and no replica. Any other `UNFINISHED` raises, and so does this
  one outside the scope.

## Three classes of delete path

Every path that deletes from a content table (the erasure census's `content_tables()`)
has an entry in `governance_journal.REMOVAL_PATHS`:

- **removal**: records before its first write, its kind is its path id. A removal that
  only calls another one names it in `through` and records nothing itself:
  `conversation.delete` opens a session erasure, and `tracker.source.remove` removes each
  of its namespaces through `namespace.delete`.
- **replace**: a newer row serves in the removed row's place, so a restore keeps the
  version the recovery point held (a re-ingest, a move's source key, a consolidation's
  members).
- **housekeeping**: no reader is served the rows, or a recorded removal already reached
  them (purges, settled queues, retention sweeps, a cascade of a recorded removal).

A replace or housekeeping path runs inside `not_journalled(path)`, an erasure saga's steps
inside `journalled_by("erasure.request")`. `tests/unit/test_governance_removal_paths.py`
finds each function whose statements delete from a content table and fails until its
`DELETE_SITES` entry maps it to a path.

## No journal store

`governance_journal_store` names the journal's store: `bucket` (needs
`document_object_store = s3`), `postgres` (needs the Postgres authority), or `''`, which
picks the bucket when originals go to S3, else Postgres under the Postgres authority,
else none. A store the deployment lacks stops the process at startup. With none, no
outbox row is written, and the write rule holds all the same: a removal's ClickHouse
writes are quorum writes.

## Erasure

The outbox holds no memory content, and is classified as such in the erasure census
(`NO_MEMORY_CONTENT` and `PG_NO_MEMORY_CONTENT`). An erasure leaves its rows: actor, user
and subject ids, an erasure's scope, a blacklist pattern stay plain in a row until the
row is journalled and sealed, and for at most the keep period (the longest backup
interval plus 7 days) after it, when the row's day leaves the outbox. The erasure saga's
own record goes to the outbox before the saga's first write.

## Rolling upgrades

The migrations add a table to each store; build N-1 never reads either
([rolling upgrades](rolling-upgrades.md)). A removal served by N-1 writes no record, so a
reader of the outbox counts on full coverage only once every server runs a build that
writes them (`machines.fleet_at` of `OUTBOX_MIGRATION`).

## Related

- [Storage layout](storage-layout.md)
- [Retention and erasure](../features/memory/retention-and-erasure.md)
- [Configuration](../reference/configuration.md)
