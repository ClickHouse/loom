# Governance journal

A removal takes served rows out of a table that can hold memory content, at a caller's
request: a delete, a clear, a demote, a redaction, a source, collection or namespace
removal, an erasure, a background retirement. Each one writes a restrictive record to the governance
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
   (`memory.delete`, `memory.delete_version`, `memory.clear`, `memory.demote`,
   `knowledge.delete`, `knowledge.bulk_delete` and the source side of `knowledge.move`)
   writes its record in the head's own transaction (`commit_pending`, called by
   `pg_memory.commit_versions`, `pg_shared.commit` and `pg_documents.commit`), so the
   removal and its record commit together. A block that writes before that commit, or
   makes none, writes the record on its own first (`record_pending`): a `knowledge.delete`
   of a source with no live document, and a `knowledge.bulk_delete` that retires chunks
   of already-deleted or orphaned sources before its tombstones, or names no live
   document. When the block ends with no such commit, or raises, the record is written on
   the way out: a commit may have landed although its caller saw an error, and replaying
   a restrictive record only restricts. A block that knows it removed nothing drops the
   record instead (`removed_nothing`): a `knowledge.delete`, a `knowledge.bulk_delete`
   or the source side of a `knowledge.move` whose tombstone the document store refused
   before writing anything, because the head moved, an erasure removed the document, a
   legal hold was placed since the call's check or the holds could not be read; a
   `memory.demote` that found no live head; a `memory.delete_version` whose tombstone was
   refused and whose reconciliation of the key, inside the same removal, found it moved
   on or erased. A tombstone that reconciliation writes commits the record. A row per
   record id is kept, so a record written twice is stored once. A failed write on the way
   out never hides the block's own error.

A handler that reads before it writes enters its removal once the read found something to
remove and its preconditions held, so a refused removal writes no record:
`knowledge.delete` of a missing source, with a conflict on its revision, refused by the
document rules or under a legal hold; `knowledge.bulk_delete` refused by the rules or a
hold; `namespace.delete` of a held namespace, whose hold check and record both run under
the lock a hold's placement takes; a branch of `code.repo.remove` or
`code.repo.remove_all` that cannot be retired, is under a legal hold or is too close to
the call's write deadline, since each branch records its own removal under the same
locks once those checks pass; a ClickHouse `memory.demote` of a key with no live shared
row and a ClickHouse blacklist sweep that matched nothing. A connected account's stop
records once the stop is allowed, before its fence moves and before its row and its
sources stop. A removal whose read runs inside its own write records even when it finds
nothing: a working-memory block delete and a blacklist sweep's Postgres pages. An allowed
`knowledge.bulk_delete` records every source it names, found or not. Replaying such a
record removes nothing.

The identity columns of a record name the scope the removal was asked for. A
`memory.clear` stores `*` on each open axis, in its body and its identity columns alike:
the agent or user axis when it clears every agent or every user, and always the session
axis, since it clears every session's rows. `-` is the value of a row with no agent, user
or session.

A record body holds ids, offsets, filters and org-salted person hashes, never memory or
document text: `canonical` refuses a `content`, `text`, `title`, `summary`, `query` or
`prompt` key at any depth, a list of more than 500 items and a body over 16 KB. A removal
over a long list writes one record per page of at most 200 ids, fewer when long names
would take the page over 16 KB (`paged`). A document is named by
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
delete, so rows leave only as whole day partitions; an org's deletion keeps its rows
(build N-1's excepted, see [rolling upgrades](#rolling-upgrades)).
Nothing reads or drops outbox rows yet. The default store (`''`) is on wherever originals
go to the document bucket or Postgres holds live memory, so those deployments write rows
from the upgrade on, with nothing set: one row per removal (one per page of ids), of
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
  `conversation.delete` opens a session erasure, `namespace.gc` erases idle bench
  namespaces through erasure requests, and `tracker.source.remove` removes each of its
  namespaces through `namespace.delete`.
- **replace**: a newer row serves in the removed row's place, so a restore keeps the
  version the recovery point held (a re-ingest, a move's source key, a consolidation's
  members).
- **housekeeping**: no reader is served the rows, or a recorded removal already reached
  them (purges, settled queues, retention sweeps, a cascade of a recorded removal).

A replace or housekeeping path runs inside `not_journalled(path)`, around its delete calls
or the worker pass that makes them, and an erasure saga's steps run inside
`journalled_by("erasure.request")`. `tests/unit/test_governance_removal_paths.py` finds
each function that deletes from a content table: through its own statements, the string
constants it names (its module's or imported ones, f-strings and tuples of table names
included), or a delete helper it calls with the table, as `redaction.delete_by_key`
takes one. A statement's `$n` or `{name:Type}` parameters say which store it runs on.
The test fails until the function's `DELETE_SITES` entry maps it to a path whose tables
hold every table it deletes from, and fails for a path that no `removal`,
`not_journalled` or `journalled_by` call names.

The scan does not follow a loop over a tuple of tables built at import, as the authority
migration's deletes are, so `tests/unit/test_authority_mover.py` and
`tests/unit/test_authority_copy.py` check the tables of the journal path each of them runs
inside: a scope's copy (`authority_mover.copy_scope`) runs on `authority.move` and a
namespace's removal from the pre-copy (`authority_copy._forget`) on `authority.copy_forget`,
the two paths naming exactly the tables they delete, `authority_copy.SCOPE_TABLES`, and an
org's removal from it (`authority_copy.forget_org`) on `org.delete`, whose tables are every
content table.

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
and subject ids, an erasure's scope and a blacklist pattern stay plain in a row until the
row is journalled and sealed. Nothing journals, seals or drops outbox rows yet, and an
org's deletion keeps them, so an erased person's ids stay in the outbox with no bound.
Once rows are journalled, a row stays for at most the keep period (the longest backup
interval plus 7 days) after it, when its day leaves the outbox. The erasure saga's own
record goes to the outbox before the saga's first write.

## Rolling upgrades

The migrations add a table to each store; build N-1 never reads either
([rolling upgrades](rolling-upgrades.md)). A removal served by N-1 writes no record, so a
reader of the outbox counts on full coverage only once every server runs a build that
writes them (`machines.fleet_at` of `OUTBOX_MIGRATION`). N-1's org deletion lists the
ClickHouse tables with an `org` column and does not keep this one, so an org deletion N-1
runs deletes that org's outbox rows, the `org.delete` record N wrote among them. Nothing
reads the outbox yet, and a reader counts on its records only from that fleet check on,
when no N-1 runs: a record lost in the window is one more of the records N-1 never writes.

## Related

- [Storage layout](storage-layout.md)
- [Retention and erasure](../features/memory/retention-and-erasure.md)
- [Configuration](../reference/configuration.md)
