# Schema checks

A schema check records which databases, tables, columns and types of a registered
ClickHouse source a shared memory or a document depends on. A namespace admin writes the
list; no model reads or extends it. The group has three experimental operations, all
absent from the dashboard:

| Operation                      | Role   | What it does                                                    |
| ------------------------------ | ------ | --------------------------------------------------------------- |
| `knowledge.schema_checks.set`  | admin  | Attaches, changes and detaches a check; audited.                |
| `knowledge.schema_checks.get`  | viewer | Reads one target's check, its declared objects and its state.   |
| `knowledge.schema_checks.list` | viewer | Reads every attached check of the namespace, each with a state. |

The two reads are on every SDK and print whole through `loom call`, as in
`loom call knowledge.schema_checks.get target_kind=document target_key=<source_uri>`
and `loom call knowledge.schema_checks.list`.

A check is evidence about a source, kept beside the content it was written for. It
changes no content and no review: no read, rank, expiry, pin, stewardship or
authorization path reads a check, and attaching one writes nothing to the target.

## What a definition binds

A definition binds three things:

- **The content hash.** The call carries `if_match_sha256`, the `content_sha256` served
  with the content the admin read. A target whose hash differs is refused with 409
  `PRECONDITION_FAILED`, and the answer carries the current hash. The row stores the
  hash and the target's version, so a reader can tell a check written for the current
  content from one written for an earlier version.
- **The registration's name.** `source` names a live query-history registration of the
  namespace. The check stores that name and nothing else of the registration: the host,
  the account and the sealed password stay in the registration.
- **The declared objects.** Each entry of `objects` is a `database`, a `table`, a
  `column` and an optional `type`. An empty `type` declares that the column exists; a
  type is stored without a `Nullable` or `LowCardinality` wrapper.

The target is a shared memory, addressed by its key and agent, or a document, addressed
by its `source_uri`. The head is read by the readers [stewardship](stewardship.md) uses,
so a check and a review bind the same hash and refuse the same targets: a missing
target answers 404, and a sensitive memory, a memory over 16,384 bytes and a document
stored without a content hash are refused with 422.

The declaration is stored in a canonical form: sorted by database, table and column, as
compact JSON. The same objects sent in another order are one definition. A call that
declares what the target's check already holds, for the same source and the same
content hash, writes nothing and answers `changed: false` with the stored check. A call
with an empty `objects` detaches the check; it reads no head, so a check whose target
is gone can be detached, and with no check attached it writes nothing.

## The source

A check names a registration that `knowledge.query_history.add` stored
([definition drafts](definition-drafts.md#evidence-and-access)). A registration has two
forms:

- With `query_log` true, the default, the worker reads the source's query log to draft
  definitions. The add needs the deployment's drafting switch and a credential that
  reads `system.query_log`.
- With `query_log` false, the source is registered for schema checks only. The add
  needs neither the switch nor the query-log grant, names no cluster, and the worker
  never reads the source.

Both forms pass the same host checks and the same read-only grant review, and both
count toward the namespace's ceiling of registrations. A check may name either form.
Every declared database must be in the registration's database allowlist.

## States

A read derives the state of an attached check from the target's live head and the
content hash the definition was written for:

| State         | Meaning                                                                 |
| ------------- | ----------------------------------------------------------------------- |
| `missing`     | The target holds no content a check can bind.                           |
| `out_of_date` | The target's content changed after the definition was written.          |
| `never_run`   | The definition was written for the content the target holds, unchanged. |

A target is `missing` when it was deleted or superseded, when it is one user's memory or
document, when it is a document stored without a content hash, and when it is a memory
whose hash is withheld (a sensitive memory, or one over 16,384 bytes). Those are the
targets `set` refuses a definition for, and the remedy is the same for each: detach the
check, or restore the content. `of_current_content` is false for a `missing` and an
`out_of_date` check.

The state is derived on every read and stored nowhere, and it changes no read, rank,
approval or review of the target. A memory revised while its head is read, or one
ClickHouse does not hold yet under the Postgres memory authority, answers 503 with a
one-second retry, never a state.

`get` answers `found: false` for a target with no check and for a detached one, and
reads no head for either. `list` answers the attached checks ordered by target kind,
key and agent. Its `state` filter takes a list of states and keeps the checks in any of
them; `counts.total` and `counts.by_state` cover every attached check whatever the
filter. A list item carries no `objects` and no `defined_by`: `get` serves them.

## Who reads a check

Whoever holds the viewer role on the namespace reads its checks: the target, the
declared objects, who declared them and the registration's name. Neither read touches
the registration row, so its host, port, account, database allowlist, credential and id
reach no answer. No answer carries a content hash: the stored hash is compared with
the live one on the server and is never served.

A token narrowed to one user or one session reads no check: a check is the namespace's
record about content the namespace shares. A caller without the viewer role on the
namespace gets the refusal every operation gives.

## Bounds

| Bound                                   | Value |
| --------------------------------------- | ----- |
| Entries in one declaration              | 200   |
| Distinct tables in one declaration      | 20    |
| Characters in a declared type           | 128   |
| Characters in a database, table, column | 128   |
| Attached checks in a namespace          | 500   |

A name is a letter or an underscore followed by letters, digits or underscores, so a
declared name needs no quoting and is never read as two. A refusal names the entry and
the field, as in `objects[3].database`. The ceiling is checked only for a target that
has no check: changing an attached check is always admitted. None of the bounds is a
setting.

## The size the list is designed for

The list is designed for a namespace at the ceiling whose checks run hourly for a year:
500 attached checks over 4,380,000 rows. It is one statement over the namespace's range
of the sort key, grouped by target, that keeps the targets whose newest `define` or
`remove` row is a `define`. The statement reads neither `objects` nor `evidence`, the
two wide columns, and returns at most 501 rows; the heads of the listed targets are two
more reads, one for the memories and one for the documents. The list is whole: it has
no page and no cursor, and a result that reaches the statement's bound fails the call
instead of being served as the whole list.

Past the designed size the list slows in proportion to the namespace's rows. No row is
deleted to keep it fast.

## The row

`loom.knowledge_schema_checks` is an append-only `MergeTree` table ordered by
`(org, namespace, target_kind, target_key, agent, at)`. Each write appends one row:

- A `define` row carries a fresh `definition_id`, the target's `target_sha256` and
  `target_version`, the `source_name` and the canonical `objects`.
- A `remove` row carries the `definition_id` it ends and no hash, source or objects.

The newest `define` or `remove` row of a target says whether a check is attached, and a
row is stamped at least one millisecond after the newest row its call read, so the
order of a target's rows is the order of its writes. `target_kind` and `event` are plain
strings, and the `outcome`, `reason`, `ok_count` and `evidence` columns are empty on
both events. Every row carries the identity tuple, the caller as `actor` and a
`source_class`. A document's row has agent `-`.

The audit row of a call keeps the target's kind, key and agent and a hash of the
declared objects.

## The lease and the fence

A call runs in this order: the request's shape, the fleet, the namespace's lease, the
registration and its allowlist, the target's head and the hash, the target's newest
row, the ceiling, the write.

- **The namespace's lease** `schema_checks.set/{org}/{namespace}` is held for 30 seconds
  at most and covers every read and the write. One call at a time changes a namespace's
  checks, so the equal-definition answer and the ceiling are exact under concurrent
  calls. A call that finds the lease held answers 503 with a one-second retry and has
  read nothing.
- **The write fence** `schema_checks.writer/{org}` is the durable lease the insert and
  both erasure steps take. Under it the write reads whether an erasure of the namespace
  or of the caller started since the call began, and refuses with 422 if one did.

Every statement on the table runs with sequential consistency, so a call that lands on
another replica than the last write still reads it.

## Erasure

The table has a census row and two steps:

- `schema_checks.delete` deletes a namespace's rows in a namespace erasure.
- `schema_checks.scrub` replaces the erased user as `actor` in a user erasure. The rows
  stay: the check belongs to the namespace's content, not to the admin who wrote it.

Both steps hold the write fence, so no row is written into a scope while its erasure
runs. Removing a registration deletes no check: a check that names a removed
registration stays attached until an admin changes or detaches it.

## What fails closed

- A live replica whose schema version is below the table's migration, or a fleet whose
  heartbeats cannot be read, refuses the write with 503 and a 30-second retry. The fleet
  is read before the lease and again under it.
- A token narrowed to read scopes cannot call any of the three operations.
- A head that cannot be read refuses the read with 503; a list that reaches its bound
  fails.
- A registration that is missing or removed, a database outside its allowlist, a
  malformed or repeated entry and a declaration over a bound are refused with 422 and
  store nothing.
- A changed target is refused with 409, never bound to the hash the caller sent.
- Under the Postgres memory authority the head readers wait for ClickHouse to hold what
  was committed, and answer 503 past the wait.

## Rolling upgrades

A build without the table has no erasure step for it and answers the operation as an
unknown one. So `knowledge.schema_checks.set` refuses while any live replica's schema
version is below the table's migration, or no heartbeat has been read (`require_fleet`,
`SCHEMA_CHECKS_MIGRATION`), and no row exists before every replica can erase it
([rolling upgrades](rolling-upgrades.md), rule 135). After a rollback, an erasure the
older build runs leaves the rows; the
[rollback note](../operations/upgrades.md#rollback) says what to run again.

A build without the `query_log` column registers every source for drafting, so a
registration for schema checks only waits for the fleet in the same way (rule 136).

The two reads write nothing and have no fleet gate: a replica that serves them has the
table, and a build without them answers them as unknown operations.

## Alternatives considered

- **A tracker source.** A tracker source is an entry of the organization's source map,
  added by a writer or set in the operator's configuration, with one database mapped
  onto an issue tracker's tables. A check needs a source that a namespace admin
  registers with a database allowlist and that the namespace's erasure deletes, which
  the query-history registration already is.
- **A table for definitions and one for results.** Two tables need two erasure steps,
  two census rows and a join on every read. One append-only table keyed by target holds
  both kinds of event, and the newest row of each kind is one aggregate.
- **A separate operation to detach.** Detaching is the declaration of no objects, so
  `set` with an empty list covers it with the same lease, fence and audit.
- **Binding the registration's id.** An id changes when a registration is removed and
  added again, as an admin does to rotate a credential or to change its form. Binding
  the name keeps the check attached through that.

## Source entry points

- `server/knowledge/domain/schema_checks.py` — the vocabulary, the bounds, the
  canonical form of a declaration and `state_of`.
- `server/knowledge/app/schema_checks.py` — the three handlers, `require_fleet`.
- `server/knowledge/store/schema_checks.py` — every statement on the table.
- `server/knowledge/api/ops_schema_checks.py`,
  `server/knowledge/api/models_schema_checks.py` — the operations and their wire
  models.
- `server/knowledge/app/query_history_sources.py` — the registration and its two forms.
- `server/memory/app/stewardship.py`, `server/knowledge/app/document_reads.py` — the
  head readers.
- `server/erasure/store/steps_ledgers.py` — `delete_schema_checks_by_namespace`,
  `scrub_schema_checks_by_user`.

## Invariants

- A check changes no content, review or rank, and no read path depends on one.
- A definition binds the hash its caller read.
- A check stores the registration's name and no credential, host or account.
- No model writes or extends a declaration.
- Every write waits for a fleet whose erasure covers the table.
- A state is derived from the live head on the read and is stored nowhere.
- A read serves the registration's name and no content hash.

## Related

- [Definition drafts](definition-drafts.md) — the registration a check names.
- [Stewardship](stewardship.md) — the head readers and the targets they refuse.
- [Rolling upgrades](rolling-upgrades.md) — rules 135 and 136.
