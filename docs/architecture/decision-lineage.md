# Decision lineage

The decision extractor mines decisions from knowledge documents
([extract decisions from a document](../features/tasks-and-decisions.md#extract-decisions-from-a-document),
[mining decisions](../features/knowledge.md#mining-decisions)). Each decision it records
is a memory row; its lineage edge records the document the row was mined from, the
section, the quotes the model cited and what happened to the row since. This page
explains the edges, who writes them, how the extractor and the lineage worker read them,
when a decision stands behind a person rather than its document, how a decision whose
document is gone reads, and how an erasure reaches the quotes.

| Term               | Meaning                                                                                                                                                                              |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Extractor decision | A `loom.memory` row with `memory_type = 'decision'`, agent `loom-decisions`, user and session `-`, whose `source_resource_id` is `knowledge:<doc_namespace>/<source_uri>#<section>`. |
| Lineage edge       | One row of `loom.decision_sources`: the decision `(namespace, memory_key)` was mined from the document `(doc_namespace, source_uri)`. Only extractor decisions have edges.           |
| Incarnation        | A decision key outlives its `memory_id`: a write over a tombstoned head draws a new one. Each edge carries the `memory_id` it was written for.                                       |
| Own edge           | An edge whose `memory_id` is the key's current row's.                                                                                                                                |
| Earlier edge       | An edge whose `memory_id` names an earlier incarnation of the key: the record that that incarnation was mined from that document.                                                    |
| Gone document      | A document whose head is deleted, or that has no head at all, read where its last write is (Postgres under the Postgres memory authority).                                           |

## The table

`loom.decision_sources` is a `ReplacingMergeTree(version)` keyed like `loom.memory`:
`(org, namespace, agent, user_id, session_id, memory_key, doc_namespace, source_uri)`, so
one key has one edge per document it was mined from. Besides the key, an edge holds the
row's `memory_id`, the cited `section` and `doc_revision` (0 when unknown), the
document's `origin`, `item_type` and `item_time` read from its metadata, the source's
name from its `source:<name>` tag, the uploader of the cited revision (`doc_user_id`, ''
when unknown), up to six verified quotes (`quotes`, JSON, outcome quote first, each at
most 600 characters), the support check's flags, and the edge's `state`, `cause`,
`kept_by`, `pass_id` and `judged_version`. Bloom filters on `source_uri` and `memory_id`
serve "the decisions of a document" and "the edge of a row".

| State     | Meaning                                                                                                                 |
| --------- | ----------------------------------------------------------------------------------------------------------------------- |
| `live`    | The decision is served, or standing and judged later; its document was live when the edge was written.                  |
| `kept`    | The document is gone and the row stays, frozen (below); `kept_by` says why. The decision reads "source gone".           |
| `retired` | The row was tombstoned with no content refusal; `cause` says why.                                                       |
| `deleted` | The row was purged. The edge holds no quote, flag, section, address or uploader: `source_uri` and `doc_user_id` are ''. |
| `refused` | The decision's content was refused. No extractor write, drop or backfill touches it.                                    |

The extractor and the lineage worker write `live` and `kept` edges. Nothing in this build
writes the other three states; the store's `set_edge_state` writes them, and every reader
above handles them.

## Writers and the version rule

Every rewrite of a stored edge lands only over the version its writer read, at that
version plus one: `set_edge_state` and `rewrite_edges` insert the new head from the stored
row with a condition on the version, read the answer back and report a head that moved
since. `drop_edges` deletes an edge only up to the version it read, by its full key and
with no state predicate, so a version written since (an erasure stamp) stays and an
older `kept` version cannot surface under `FINAL`. No writer rewrites an edge from its own
copy. Every list parameter is sliced to one form field (`ch_params.chunks`), so a few
hundred long addresses never exceed a field.

- **The extractor** (`server/memory/app/decision_extract.py`) reads its own rows on a
  document through their edges (`edges_of_documents`), pairing an edge with the key's row
  only when the edge names the row's `memory_id`. Before that read it gives each of its
  rows in the namespace it writes that cites the document with no own edge there the edge
  the lineage worker would (`decision_cascade.backfill_cited`), so a row an older build
  mined, or one revised from this document while its edge write failed, is revised or
  retired as its own. That read takes the namespace's extractor rows citing the document
  and anti-joins them with the edges at the document's address alone, which the
  `source_uri` bloom filter serves. A dry run writes no edge: it stops with an error when
  the backfill would write one. A row whose address holds an earlier incarnation's
  `refused` or erasure-stamped edge gets none, and the run reads it as another writer's.
  In the other namespace where an earlier run may have written the document's rows, the
  run writes no edge: it refuses when a row there cites the document through its own edge
  or would get one from the backfill, so a dry run and `--apply` give one answer. After
  its writes it records each row it wrote, revised or found unchanged
  (`decision_lineage.fresh_edge` for each, then one `decision_lineage.record_mined` over
  the pairs: one read of the rows' edges, one insert of the new edges, and one rewrite
  with its read-back per slice of the stored edges that changed): a new edge, or a rewrite
  of the key's edge at this document's address when that edge names another row, is
  retired while the row is served, or is live with other quotes, section, revision or
  source. The sync worker's `may_write` is asked before that write only when there is an
  edge to write, so a run with none is not stopped by it. A row's own `kept` edge stays,
  and so does its `retired` edge while the row is not served; a `refused` edge or one an
  erasure stamped is never rewritten; an edge at another address is never touched. When it
  deletes its own row it drops the row's `live` edge, unless an erasure stamped it
  (`drop_edges` keeps the stamp). A failed edge step lists its keys in the run's
  `edges_unwritten`, as edges that may not be written: the row stays written, and the next
  run or the lineage worker writes a missing edge. A rewrite that found the stored edge
  changed since the run read it (an erasure stamp, or another writer's rewrite) lists its
  key in `edges_moved`: the edge stays as stored, since nothing rewrites a stamped edge and
  the lineage worker never rewrites a row's own edge, so only another run on the document
  updates it. Neither is a refusal, so the sync does not mine the document again for it.
- **The lineage worker** (`decision_cascade`, below) writes the edge of each standing
  extractor row that has none of its own.

An earlier edge is kept, never dropped: the key's versions keep that incarnation's text
(`memory.history`), and an erasure of its document reaches that text through the edge.
The extractor's check for rows in another namespace (`_rows_elsewhere`) counts a live
row there that carries its own edge on the document, or that has no edge yet and would
get one from the backfill; an edge alone, or an earlier one, is no row.

## The frozen rule

A decision whose row a person or a process stands behind is frozen: the extractor does
not revise it from its document, and a removal of its document keeps it. The first match
names the reason (`lineage.frozen_reason`):

| Order | `kept_by`  | True when                                                                                                                    |
| ----- | ---------- | ---------------------------------------------------------------------------------------------------------------------------- |
| 1     | `pinned`   | The row is pinned.                                                                                                           |
| 2     | `attested` | `memory.verify` attests the row's current content.                                                                           |
| 3     | `edited`   | The first version holding the row's current content was written by an actor other than the extractor's (`EXTRACTOR_ACTORS`). |
| 4     | `outcome`  | `decision.outcome` recorded an outcome (`decision:outcome-known`).                                                           |
| 5     | `restored` | The row's own edge is `kept` with `kept_by = restored`: a person restored the row after its document was removed.            |

The author comes from `loom.memory_versions` (`decision_sources.content_authors`, the
actor of the first version holding the head's `content_sha256`). `EXTRACTOR_ACTORS` is
the sync worker's actor, `loom decisions extract`'s and '' (a row written before actors
were recorded): a new extractor caller under another actor must be added, or its rows read
as edited. An author that could not be read is never guessed: the extractor keeps the row
as it is, and the lineage worker writes no edge for it that pass. An earlier edge never
freezes a row: a person restored that incarnation, not this one.

The extractor reports a frozen row the document contradicts: it tags it
`source-changed`, counts it `flagged_pinned` and prints the body a maintainer may record,
with a note that names the reason. It reads a recorded outcome from the decision's
record rather than the tag, right after pinned and attested: recording an outcome
rewrites the row's text, so the rule reads its writer as an edit, and a re-record from
the document would drop the outcome. Such a row is kept by its record and has its own
report line ("its outcome is recorded; re-recording would lose it").

## Backfill

The `decision_cascade` worker (every 300 seconds) gives each standing extractor row that
has no own edge one: a row an older build mined, or one written while its edge write
failed. A pass visits the namespaces that hold edges and those a discovery read found
holding extractor rows (the discovery runs every six hours, 30 minutes after a failed
one), in key order from the cursor the worker supervisor stores. A namespace is
backfilled only when its write mark moved, its last run stopped at its row bound, or six
hours went by, so a quiet namespace costs no statement; no namespace starts past 80% of
the pass deadline. One namespace's turn runs under its lease
(`decision_cascade:<org>:<namespace>`) and reads at most 2,000 rows, in batches of 500
keys that hold no own edge (`unbacked_keys`), resuming after the last key it read.

For each row it parses the citation and reads the document's head:

- a citation that names no document gets no edge, with one warning per pass for the key;
- a live document, or a row that is not `active`, `conflicted` or `proposed`: a `live`
  edge with no quotes and `doc_revision` 0;
- a gone document and an `active`, `conflicted` or `proposed` row: the frozen rule
  decides: `kept` with `cause = unknown` and the reason, or `live` when nothing freezes
  the row;
- the key's earlier edge at the same address is rewritten over the version read; a
  `refused` edge or one an erasure stamped stays.

A new edge is written at the time the backfill read that the key had none, so an edge the
extractor writes for the row in the meantime, with its quotes, outranks it under `FINAL`.

The backfill writes edges only, never a memory row. Its status row counts `backfilled`
and `namespaces`.

## Source gone

A decision whose own edge is `kept` reads as standing while its source is gone:

- `use_guidance` answers `freshness.source: missing` for it (one read of the kept edges
  by memory id; a failed read leaves the other states and records the degradation
  `use_guidance: lineage_unread`), so its guidance asks to recheck the source;
- the curator's stale list and the worklist's `evidence_changed` kind list it with
  `source_gone` ([a cited document](curator.md#a-cited-document)), read from the
  namespace's kept edges of served rows.

Nothing in this build turns a `kept` edge back to `live`: the extractor leaves a row's own
kept edge, and the backfill skips a row that has one. A decision whose document is
restored or written again after the backfill kept its edge goes on reading "source
gone".

## Erasure

Quotes are document text, so the erasure census counts the table:

- **Namespace** (`decision_sources.delete`): every edge of the namespace's decisions is
  deleted, then the edges of other namespaces' decisions that quote its documents are
  stamped. The census counts the namespace's edges and the other namespaces' edges that
  still hold text of its documents.
- **User** (`decision_sources.scrub`, before `documents.tombstone`): every edge quoting a
  document the user wrote is stamped with no uploader. The edges are found by
  `doc_user_id`, and through `loom.documents` (every version) while the documents exist,
  so an edge written before its uploader was known still counts.

A stamp rewrites the head as stored with no quote, flag or section and `cause =
'erasure'`, keeping its state and `changed_at`, at a version at least 1 second above every
version its round read, then deletes the older versions. Keys are chosen from every version, not
the `FINAL` head, so a head stamped over older text-bearing versions (a step stopped
between its insert and its delete, or a stale rewrite that landed under the stamp) is
chosen again. A key chosen by three rounds in a row fails the step, and the saga runs it
again. No extractor write or backfill rewrites an edge stamped `erasure`. The steps change
no decision row: a decision in another namespace mined from an erased document stays, as
[extract decisions from a document](../features/tasks-and-decisions.md#extract-decisions-from-a-document)
says of `--into repo`.

`loom erasure-re-verify --completed-since <time> --resume` repairs an erasure that a
build with no step for the table completed: it counts the edges the census would count
numbered before the saga's census and runs the same steps bounded to those versions. A
version is its writer's clock in nanoseconds, except a rewrite's, which is the version it
read plus one, so a rewrite made since the census of an edge first written before it
counts as before and is stamped or deleted, as the saga's own step would have done. Of an
edge whose head is numbered after the census, only the versions before the census are
deleted.

## Storage and rolling upgrades

The table is in ClickHouse under both memory authorities. The extractor's edge writes and
reads, the worker and the erasure steps run on build N only; a build N-1 neither reads
nor writes the table, and the worker backfills the rows N-1 mined
([rolling upgrades](rolling-upgrades.md), rule 296).
