# Legal holds

A legal hold keeps a namespace's documents from being deleted or moved while a matter is
open. A namespace admin names what a hold preserves (a source's documents, or single
documents by address), and every path that deletes or moves a document asks the
namespace's active holds first. This page covers the table, what a hold covers, the
three layers that refuse, why a hold refuses a table TTL, who sees a hold, why placement
waits for every server, and what an erasure does to a hold. The caller's side is in
[retention and erasure](../features/memory/retention-and-erasure.md#legal-holds).

This release reads, changes and releases holds. It does not place them:
`knowledge.legal_hold.place` answers a dry run with the coverage it would have, and
refuses the placement itself with 409 `PRECONDITION_FAILED`, `detail.reason`
`holds_not_in_release`. [Placement](#why-placement-waits-for-every-server) explains why.

## The row

`loom.legal_holds` is a `ReplacingMergeTree(version)` sorted by
`(org, namespace, hold_no)`. Every change writes a new version of the whole row, at
`version = max(now in nanoseconds, the old version + 1)`, so a change never sorts below
the row it replaced.

| Column                                   | Holds                                                                                                       |
| ---------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `hold_no`                                | The hold's number in its namespace, shown as `H-7`. Numbers restart in each namespace and are never reused. |
| `state`                                  | `active` or `released`.                                                                                     |
| `reason`                                 | The matter, as the admin wrote it.                                                                          |
| `targets`                                | `(kind, value, source_id)` tuples: `source` with the source's name, or `document` with an address.          |
| `placed_by`, `updated_by`, `released_by` | The admin subjects that placed, changed and released the hold, with their times.                            |
| `erased_at`                              | Set when the namespace's erasure ran while the hold was active.                                             |

Every hold write of a namespace takes the cluster lease `legal_holds:<org>:<namespace>`.
Reads take no lease: they read `FINAL`.

## What a hold covers

- A `source:<name>` target covers every address of the namespace whose head row carries
  the tag `source:<name>`, whatever other `source:` tags it has: live documents, and
  deleted ones still in their restore window, since a tombstone carries the tags of the
  head it deleted. It also covers documents the source writes later and the documents of
  a source added again under the same name, since a document carries no source id.
  This errs toward keeping evidence. To stop covering them, an admin removes the target.
- A `document` target covers one address, whatever its tags. It preserves a document that
  no source wrote, and a document whose tags changed before the hold.

Coverage reads the head row of each address (`loom.documents FINAL` in SQL,
`argMax(tags, version)` in Python), never an older version. `loom.documents` keeps one
row per address after a merge, so an older version is not lasting evidence: a hold
preserves what the address holds when it is placed, and the text of a rewrite made before
the hold is already gone.

A write that would drop a held document's `source:<name>` tag (`knowledge.add`,
`knowledge.upsert`, `knowledge.bulk_add`, `knowledge.update_metadata`, `knowledge.ingest`,
and a `knowledge.move` whose copy replaces a deleted document at its destination) is
refused like a delete, since the hold would stop covering it. Each checks before it
claims the source and again under the claim. An ingest job whose publish would drop the
tag fails with `error_code` `legal_hold`, worded for any reader of the job's status.

## Three layers

1. **The ops refuse up front.** `knowledge.delete`, `knowledge.bulk_delete`,
   `knowledge.move` and `knowledge.source.exclude` call `assert_not_held` before they
   write, and answer 423 `LEGAL_HOLD`. A bulk delete or a move with any held document
   writes nothing, and its `detail.held` names every held address of the call, in the
   namespace `detail.namespace` names (a move's destination for a deleted document
   there). A namespace admin's refusal names the holds (`detail.hold_ids`); anyone
   else's names none.
2. **The funnel refuses every tombstone.** `server/knowledge/store/documents.py`
   `insert_many`, which every document write goes through, reads the holds of each
   namespace it tombstones in and refuses a held address with the same 423. Under the
   Postgres memory authority this runs before the head commits.
3. **Internal callers keep the document.** The sync's retirement of an absent document,
   a removed source's retirement, a repository's document retirement and the undo of an
   interrupted restore catch the refusal, log it and leave the document as it is. A
   restore whose undo is refused that way answers the failure that interrupted it
   (`PUBLICATION_PENDING` says the restore is committed), never that the restore was taken
   back. A move whose delete of the source is refused takes that document's copy back,
   and its other documents still move: the call answers the refusal for that document
   alone, worded so, with `detail.moved` naming the documents it moved.

## Fail closed

When the holds of a namespace can't be read, every document of it is held. The ops answer
503 `HOLDS_UNREADABLE` with nothing changed, except a move that meets it under one
document's claims, which keeps the other documents it moved (`detail.moved`); the funnel
refuses the tombstone the same way; the internal callers keep the document. A namespace
with more than 200 active holds, which the server never writes, also reads as unreadable.

## Why a hold refuses a table TTL

A table TTL deletes rows by age inside ClickHouse, and no TTL expression can read a hold.
So a hold can't coexist with a TTL that reaches documents or chunks:

- `LOOM_RETENTION_DOCUMENTS_DAYS` or `LOOM_RETENTION_CHUNKS_DAYS` set on the deployment:
  `place` answers `BAD_CONFIG`, `detail.reason` `table_ttl`, `detail.ttl` `deployment`.
  The operator unsets them first. Nothing refuses setting them once a hold is placed, since
  a deployment setting is read at boot: the operator leaves them unset while holds are in
  use ([configuration](../reference/configuration.md#retention)).
- A namespace's `retention_days`, where it reaches `loom.documents` or `loom.chunks`
  (`server.storage.retention_overrides.namespace_retention_applies`): `place` answers
  `table_ttl` with `detail.ttl` `namespace`, and `namespace.register` refuses to turn it
  on or change it while a hold of the namespace is active. Both checks run under the
  namespace's directory row, so a placement and a retention change can't pass each other.
- `org.set_retention` needs no check: an org default exists only under the Postgres memory
  authority, where a retention reaches neither table
  (`tests/unit/test_legal_hold_ops.py::test_an_org_default_never_reaches_documents_or_chunks`).

A source's own retention is not a table TTL, and is the setting to use beside holds.

## Who sees a hold

Every hold op needs the admin role on the hold's namespace. `knowledge.get`,
`knowledge.list`, `knowledge.source.list` and `knowledge.source.inspect` add `on_hold`,
`hold_ids` and, for a source, `documents_on_hold` to a namespace admin's answer, and leave
them out of anyone else's. A writer whose delete is refused learns that a namespace admin
preserves the document, and nothing about the matter.

`knowledge.legal_hold.list` with `namespaces: ["*"]` lists the holds of every namespace of
the org that the caller may read. It needs an org admin, reads the visible namespaces
before its `LIMIT`, and answers `partial` when restricted namespaces or collections were
left out. When the server can't tell which namespaces are restricted, it refuses with
`AUTH_INSUFFICIENT`, `detail.reason` `classification_unavailable`.

MCP lists `place`, `list` and `get`, and hides `update` and `release`: a release lets
deferred deletions run, and a person decides that on the Legal holds page or with
`loom holds`.

## Changing and releasing

`update` adds or removes targets or rewrites the matter; `release` ends the hold. Both
answer `would_run`, what the change lets run: `documents_let_go`, the documents the hold
stops preserving, and `let_go_kept`, those another active hold still preserves. When
something waits on the hold, a dry run answers `would_run.preview_sha256`, and the change
applies only with `confirm` set to the hold id and that hash; a different answer under the
lease is 409 `PRECONDITION_FAILED`, `detail.reason` `preview_stale`, and the caller
previews again. When nothing waits, the change applies at once.

## Why placement waits for every server

A hold is only as strong as the oldest server still running: a server that predates holds
deletes a held document without asking. So placement opens only once every server runs a
build in which every deleting path honours holds. `PLACES_HOLDS` says whether this build
places at all, and `place_ready()` whether the fleet is there. `list` answers which state
applies in `placement`: `not_in_release` (this build), `rolling_out` (some server is older;
`place` answers 503 `OVERLOADED`, `detail.reason` `holds_not_ready`) or `open`.

## Rolling upgrades

The table is migration `244_legal_holds.sql`. A build without it never reads the table.
`update` without `add_targets` and `release` answer 503 `OVERLOADED` until every server is
at that migration (`machines.fleet_at`). A rollback below it leaves rows nothing reads and
documents deletable, so release holds before rolling back. The rule is in
[rolling upgrades](rolling-upgrades.md).

## Erasure and a hold

The namespace erasure's step `legal_holds.release_erased` runs after
`living_documents.delete`:

- A hold released before the erasure is written once more with its reason, targets and
  subjects scrubbed, and its older versions are deleted. Its number stays, so it is never
  reused.
- An active hold outlives the erasure by design: it is marked `erased_at` and kept. When it
  is released, the release writes it scrubbed. Its older versions, with the matter and the
  subjects, stay until a merge of the table folds them: this release deletes none of them.

Org deletion (`org.delete`) is outside hold scope: it removes held documents and every
hold with the org's other rows. Preserve what a matter needs (`erasure.export`, the
store's own copies) before an org is deleted.

## Source entry points

- `server/knowledge/domain/legal_holds.py`: the hold, its targets, `HeldSet`, the coverage
  SQL (`HELD_DOCUMENTS_SQL`) and `would_run_sha256`.
- `server/knowledge/store/legal_holds.py`: every statement on `loom.legal_holds` and the
  coverage reads.
- `server/knowledge/app/legal_holds.py`: `held_set`, `held_documents`, `assert_not_held`,
  `assert_tags_kept`, `table_ttl_reason`, the five handlers and the admin-only fields.
- `server/knowledge/store/documents.py`: `_refuse_held`, the funnel's backstop.
- `server/identity/app/namespace.py`: `_refuse_table_ttl_under_holds`.
- `server/erasure/app/saga_steps.py`: `_step_release_erased`;
  `server/erasure/store/steps_ledgers.py`: `scrub_released_holds_by_namespace`.

## Invariants

- No document a hold covers is tombstoned: every tombstone goes through the funnel, which
  reads the holds.
- An unreadable hold list holds every document of its namespace.
- A hold is placed only while no table TTL reaches documents or chunks, and a namespace's
  retention is not turned on or changed while one of its holds is active. The deployment's
  `LOOM_RETENTION_DOCUMENTS_DAYS` and `LOOM_RETENTION_CHUNKS_DAYS` are the operator's to
  leave unset.
- Only a namespace admin learns a hold's id or matter.

## Related

- [Retention and erasure](../features/memory/retention-and-erasure.md#legal-holds)
- [Knowledge documents](../features/knowledge.md#replacing-editing-and-deleting)
- [Storage layout](storage-layout.md)
- [Storage authority](storage-authority.md)
