# Decision lineage

The decision extractor mines decisions from knowledge documents
([extract decisions from a document](../features/tasks-and-decisions.md#extract-decisions-from-a-document),
[mining decisions](../features/knowledge.md#mining-decisions)) and from merged pull
request descriptions
([decisions in pull requests](../features/tasks-and-decisions.md#decisions-in-pull-requests)). Each decision it records
is a memory row; its lineage edge records the document the row was mined from, the
section, the quotes the model cited and what happened to the row since. This page
explains the edges, who writes them, how the extractor and the lineage worker read them,
when a decision stands behind a person rather than its document, how a decision whose
document is gone reads, how an erasure reaches the quotes, and how a decision's version
and digests are read, and how its history is served.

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
serve "the decisions of a document" and "the edge of a row". The columns of a decision's
versions, `said_at`, `speaker` and `speaker_keys`, `record_ids`, `scope` and `stance`
([versions and their sources](#versions-and-their-sources)), are written by the extractor
([versions and scopes](#versions-and-scopes)). A re-mine's rewrite writes `said_at`,
`speaker`, `speaker_keys` and `scope` once every live server keeps one record per mined
decision, and keeps the stored ones before then. It keeps the stored `record_ids` and
`stance`, which only a placement sets, on its own edge and on each edge of its target that
names no version, pinned first, except over an earlier incarnation's edge, whose versions
and stance are of a row that is gone. `purged_label` holds what the decision purge recorded
of the decision's label, which its `deleted` edge keeps
([the decision purge](#the-decision-purge)).

| State     | Meaning                                                                                                                 |
| --------- | ----------------------------------------------------------------------------------------------------------------------- |
| `live`    | The decision is served, or standing and judged later; its document was live when the edge was written.                  |
| `kept`    | The document is gone and the row stays, frozen (below); `kept_by` says why. The decision reads "source gone".           |
| `retired` | The row was tombstoned with no content refusal; `cause` says why.                                                       |
| `deleted` | The row was purged. The edge holds no quote, flag, section, address or uploader: `source_uri` and `doc_user_id` are ''. |
| `refused` | The decision's content was refused. No extractor write, drop or backfill touches it.                                    |

The extractor writes `live` edges; the lineage worker's backfill writes `live` and
`kept`, its cascade (below) `retired`, `kept` and `live`; the decision purge writes
`deleted`. No writer sets `refused` yet; the store's `set_edge_state` writes every state,
and every reader above handles them.

## Writers and the version rule

Every rewrite of a stored edge lands only over the version its writer read, at that
version plus one: `set_edge_state` and `rewrite_edges` insert the new head from the stored
row with a condition on the version, read the answer back and report a head that moved
since. `drop_edges` deletes an edge only up to the version it read, by its full key and
with no state predicate, so a version written since (an erasure stamp) stays and an
older `kept` version cannot surface under `FINAL`. No writer rewrites an edge from its own
copy. The one write of an own copy is the extractor's put-back of an edge its retire
dropped (below): at the version read, so an erasure stamp written since outranks it, and
only under a principal's delete of the row, which a namespace erasure or a purge does not
leave. Every list parameter is sliced to one form field (`ch_params.chunks`), so a few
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
  source. The decision mining worker's `may_write` is asked before that write only when
  there is an edge to write, so a run with none is not stopped by it. A row's own `kept`
  edge stays, and so does its `retired` edge while the row is not served, or while the
  row's own edges mark a person's restore (every one `retired`, or one kept for it:
  `decision_lineage.restore_marked_by`): the cascade's next pass writes that restore on
  the edges at gone documents and turns this one live (R8), or turns it live once every
  document is back (R11), where a rewrite here would take the restore with it; a `refused`
  edge or one an erasure stamped is never rewritten; an edge at another address is never
  touched. Before it deletes its own row it drops the row's `live` edge, unless an
  erasure stamped it (`drop_edges` keeps the stamp): a tombstone under a `live` edge
  naming the row reads as a person's delete
  ([pull request descriptions](#pull-request-descriptions)). A row resting on a rolling
  copy has its edge stamped instead
  ([retiring one source](#retiring-one-source-of-a-decision)). A drop that
  fails leaves the row, reported as refused. A tombstone that does not land, because the
  row was deleted or rewritten since the read, puts the dropped edge back at the version
  read only when the key's newest version is a principal's delete of the row
  (`lineage.deleted_by_principal`), so that delete still reads as one and an edge written
  since outranks it. Any other newest version keeps the edge dropped: none (a namespace
  erasure or a purge took the key's versions, and the edge's quotes with them), a
  cascade tombstone, a standing row (rewritten since, which the backfill gives an edge),
  or a `memory.delete_version` tombstone, which may be another run's retire of the row
  and would then read as a person's delete. So a principal's own
  `memory.delete_version` that wins this race is not told apart, nor is a delete
  ClickHouse does not hold yet under the Postgres authority, and a put-back that fails
  is listed in `refused` with nothing writing that edge again: in those cases the delete
  does not read as a person's, and a later run may write the decision again while the
  source states it. A row whose tombstone write fails stands without an edge until the
  next run's backfill gives it one. A failed edge step lists its
  keys in the run's `edges_unwritten`, as edges that may not be written: the row stays
  written, and the next run (or, for a document, the lineage worker) writes a missing
  edge. A rewrite that found the stored edge
  changed since the run read it (an erasure stamp, or another writer's rewrite) lists its
  key in `edges_moved`: the edge stays as stored, since nothing rewrites a stamped edge and
  the lineage worker never rewrites a row's own edge, so only another run on the document
  updates it. Neither is a refusal, so the decision mining worker does not mine the
  document again for it.
- **The lineage worker** (`decision_cascade`, below) writes the edge of each standing
  extractor row that has none of its own.

An earlier edge is kept, never dropped: the key's versions keep that incarnation's text
(`memory.history`), and an erasure of its document reaches that text through the edge.
The extractor's check for rows in another namespace (`_rows_elsewhere`) counts a live
row there that carries its own edge on the document, or that has no edge yet and would
get one from the backfill; an edge alone, or an earlier one, is no row.

The extractor (the decision mining and pull request workers, `loom decisions extract` and
`loom decisions extract-pr`), the cascade, the re-derivation worker and the split of a
narrowed source's decisions write in no request. Each judges the peers of a row it writes
or revises in the label scope of no principal, only the rows every reader of the namespace
reads, and reads its own rows as any read with no caller reads them ([reading labelled
rows](labels.md#reading-labelled-rows)). So a decision that carries a removal entry whose
rule lapsed flags none of their rows `conflicted` and keeps no candidate of the extractor
unwritten as a frozen restatement of it, while a row of their own that carries one is
still revised, moved or retired.

## The frozen rule

A decision whose row a person or a process stands behind is frozen: the extractor does
not revise it from its document, and a removal of its document keeps it. The first match
names the reason (`lineage.frozen_reason`):

| Order | `kept_by`  | True when                                                                                                                                                |
| ----- | ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1     | `pinned`   | The row is pinned.                                                                                                                                       |
| 2     | `attested` | `memory.verify` attests the row's current content.                                                                                                       |
| 3     | `edited`   | The first version holding the row's current content was written by an actor other than the extractor's (`EXTRACTOR_ACTORS`).                             |
| 4     | `outcome`  | `decision.outcome` recorded an outcome (`decision:outcome-known`).                                                                                       |
| 5     | `restored` | The row's own edge is `kept` with `kept_by = restored` while one of its own documents is gone: a person restored the row after its document was removed. |

The author comes from `loom.memory_versions` (`decision_sources.content_authors`, the
actor of the first version holding the head's `content_sha256`). `EXTRACTOR_ACTORS` is
the sync worker's actor, the `loom decisions` commands' (`process:cli:decisions`),
read-back's (`worker:code-pr-decisions`) and '' (a row written before actors were
recorded): a new extractor caller under another actor must be added, or its rows read as
edited. An author that could not be read is never guessed: the extractor keeps the row
as it is, and the lineage worker writes no edge for it that pass. An earlier edge never
freezes a row: a person restored that incarnation, not this one. A restore freezes the
row only while one of its own documents is gone: once every one is live again the row
answers to them, so the cascade releases its edges, or purges it when the privacy mark
reaches it (R9). While one is gone, a reason the row takes after the restore (a pin, an
attestation, an edit, an outcome) leaves the restore on its edges: R8 writes every edge
it keeps, and a version plan every edge it keeps for the active version,
`kept_by = restored`, and the frozen rule reads the later reason from the row on every
pass and the restore from any own edge kept for it (`lineage.restore_edge`), whichever
edges come first, so an unpin leaves the row kept by the restore. A person's
`memory.restore` of a row R10 retired writes no edge, so every own edge stays `retired`,
which marks the restore too (`lineage.restore_marked`). While an own document is gone,
R8 keeps such a row on the first pass after the restore, even with no reason on the row
and with no mark: it writes the edges at gone documents `kept` with `kept_by = restored`
and turns those at live documents `live`. Neither a mining nor a document's restore
rewrites a `kept` edge, so the restore holds when a document that is back is mined
again, or restored, and then deleted again. Before that pass neither turns the edges of
a person's restore live: a mining leaves a row's own `retired` edge while its own edges
mark a restore (`decision_lineage.left_as_stored`), a placement onto such a row waits
for the pass, the retire step keeps it when the document no longer states it, and a
`knowledge.restore` leaves it as it is, its edge `retired` (`restore_for_document`). A
`knowledge.restore` of one document of a retired row turns that document's edges live,
so a row it brought back marks no restore: with another document still gone the mark
purges it (R9), and once that document is gone again R10 retires it. It stamps those
edges before it restores the row, so a restore cut short between the two marks none
either ([restore](#restore)).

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

## Pull request descriptions

Read-back runs the extractor over a merged pull request's title and description
(`pr_decision_extract.extract_pr`, `loom decisions extract-pr`). The source is not a
knowledge document, so `extract_document` loads a document into an `ExtractSource` and
`extract_pr` builds one for the PR, and one `extract_source` reads either.

- **Citation and edge.** A row cites `pr:<host>/<owner>/<name>#<n>`
  (`lineage.pr_citation`, parsed back by `parse_pr_citation`), which is also the edge's
  `source_uri`, with `doc_namespace` the repository's trunk code namespace where the rows
  go. The edge reads origin `document` and item type `pr_description`, so every read that
  serves `origin` keeps its closed list. Its `section` is '', `doc_revision` 0,
  `doc_user_id` `-` and `item_time` the merge time. Its quotes have no character range
  and no turn: the description is read stripped of its Loom block, comments, checkbox
  lines and CI blocks, which is no stored text a range could count in.
- **Own-edge backfill.** The lineage worker and the document backfill read `knowledge:`
  citations only, so before its read a PR's run gives each trunk extractor row whose
  citation is exactly this PR's and that has no edge at it (`unbacked_keys(exact=True)`)
  the `live` edge with no quotes (`_backfill_pr`); its own edge step then rewrites that
  edge with the quotes. A dry run stops with an error when such an edge is owed, and a
  failure of the backfill stops the run before any model call, as a failed read of the
  extractor's rows does. A row whose address holds a `refused` edge gets none.
- **Held candidates.** The support check reads, beside the extractor's stored rows, the
  lines of the PR's unedited Loom block (`block:<i>`), the statements of the team
  decisions the PR's linked runs recorded in the trunk (`run:<i>`, at most 5 runs and 50
  decisions), and the decisions a person deleted (`deleted:<i>`, at most
  `LOOM_MEMORY_DECISION_EXTRACT_KNOWN_MAX`). A candidate it names as the same as one of
  them writes nothing and reports `already_in_block`, `already_recorded` or
  `deleted_by_person`. Those ids never enter the verdicts on stored
  rows, so the retire step never judges them. A held candidate does not keep the retire
  step off the extractor's own row under its key: a row the description no longer states
  is deleted, or tagged `source-changed`, as any other.
- **Deleted by a person.** A tombstone carries the deleted row's own actor, so the
  edge and the trace tell who deleted the row: the extractor's own retire drops the
  row's edge before its tombstone, the cascade turns it `retired` or stamps its tombstone
  `decision_cascade:`, and the decision purge blanks its address. A key whose newest
  version (`decision_sources.last_versions`) is a tombstone of the row its `live` edge at
  the source names, under any other trace (`lineage.deleted_by_principal`), and whose
  outcome quote the source still holds, is a decision a principal deleted
  (`memory.delete`, `memory.apply`, `memory.move`, a blacklist sweep). A candidate under
  any such key, listed or past the cap, or one the support check matches to a listed
  one, writes nothing. A row the cascade
  deleted is written again while the source states it. A pipeline that comes to
  tombstone extractor rows must drop or mark their edges, or its deletes read as a
  person's. An extractor of an earlier build tombstoned the row first and dropped the
  edge after, so where that drop failed the edge stays `live` under the extractor's own
  tombstone: nothing stored tells it from a person's `memory.delete_version`, and the
  decision is held as `deleted_by_person` once the source states it again in the same
  words ([rolling upgrades](rolling-upgrades.md#the-rules), rule 349). Documents follow
  the same rule.
- **Never gone.** A merged PR's description stays where it is and no knowledge document
  backs it. An address of the citation's shape (`lineage.PR_ADDRESS_PATTERN`, read by
  `is_pr_address` and bound for `match` in the statements: `pr:`, three or more non-empty
  path parts and `#<n>`) with no document row and no privacy removal record there is a
  PR's description (`decision_causes.is_pr_description`) and reads live: the cascade's
  candidate statement and its batch, and the M1 check, so a row with a PR edge is never
  retired for a removed document, and R4 leaves the PR edge when another hand tombstoned
  the row, so read-back still tells that delete. `removal_effects` counts a row that also
  has a PR edge as live elsewhere. A knowledge document stored at an address of that
  shape reads as any document does: gone once removed, and still gone by its record once
  a privacy removal purged its rows, so the cascade retires or purges the decisions
  mined from it. Another address that starts with `pr:` (`pr:notes.md`) is never a PR's
  description.

## Source gone

A decision whose own edge is `kept` reads as standing while its source is gone:

- `use_guidance` answers `freshness.source: missing` for it (one read of the kept edges
  by memory id; a failed read leaves the other states and records the degradation
  `use_guidance: lineage_unread`), so its guidance asks to recheck the source;
- the curator's stale list and the worklist's `evidence_changed` kind list it with
  `source_gone` ([a cited document](curator.md#a-cited-document)), read from the
  namespace's kept edges of served rows.

The extractor leaves a row's own kept edge, and the backfill skips a row that has one;
the cascade turns it back to `live` once a document it cites is live again.

## A quote on a search hit

`search.query`'s memory section serves a mined decision's hit with `quote`: where its outcome quote was said
([unified search](../features/unified-search.md#searchquery-over-http-and-the-sdks)). The search's guidance step reads
it with the decisions' trust fields, in the same round: the edges of the page's extractor rows, and the facts of the
documents their citations name (`discussion_reads.item_facts`: the title, the links, the recording file count) in each
namespace the caller may read as a viewer. A row whose speaking edge (below) quotes a document no citation names, such
as a later source that restated the decision, has that document's facts read next, in one more read for the page. A
namespace of a decision the search served counts as read; a grant that cannot be read counts as none and names
`identity: decision_source_unverified` in `degraded`.

The block is built from the row's own edge that speaks for it. An edge that names a proposal of the decision as its
version never speaks: it supports a change that waits for a reviewer, not the text the decision serves. Among the
others, an edge that supports the decision's active record comes first, so the quote states the text served; an outcome
or a correction writes an active record that no edge names, and then every edge ranks alike on this. Then a `live` edge
before a `kept` one before a `refused` one; within a state, an edge that holds a quote before one that holds none (a
`folded` one, or one whose quotes an erasure emptied); then the newest said (its `said_at`, else its document's item
time). A live folded edge therefore speaks over a retired one, and the decision serves no quote rather than a gone
source's. The active record and the ids of the stored proposals are read only for a decision whose edges name the
versions they support: the active record comes from the people read, or from the caller that read the records, else
from one statement per namespace beside one on `loom.decision_proposals`. A read of them that fails leaves those
decisions' edges out and names `decision_trust: edges_unread`, as a failed edge read does. The flags on the decision's
text come from the edge that stated it (stance `states` or `changes`), ranked the same way, and the flags on the quote
from the edge that speaks, whose quote is served. The block holds that edge's first quote, the speaker, time, offset and
link `quote_out` serves, and the quoted document's title and address. It is served only when that document's facts were
read and the caller reads its namespace, so a hit never names a document its caller cannot read, and a copy the
namespace's reads withhold has no facts. The quoted words stay on the single-row reads. With the facts read, a check
flag on a later recording file names the file count ("0:05 into recording 2 of 2") to a reader of the document, as
`memory.get` does, and only the file number to a reader of the decision alone.

The reads run under the guidance step's bound. Past it, the hit is served without `quote` and `degraded` names
`decision_trust: item_facts_unread`, or `decision_trust: quoted_facts_unread` when the bound ran out, or the read
failed, in the read of a document no citation names. A later page serves its hits from the parked list, which holds no
trust fields, and runs no quote read; an answer for another time runs no guidance step and serves none. `memory.search`
asks for no quote and reads no cited document.

Nothing is stored: a person erasure that rewrites a quote, or a purge that removes its document, changes what the
next search serves. An older build answers without `quote`.

## Filtering decisions

`decision.precedents` and `memory.list` take five decision filters, each ANDed with the others and with the op's own
filters (`server/memory/domain/decision_filters.py`):

- **`owner` and `decision_maker`** keep decisions whose row carries a people tag (`decision:owner:<key>`,
  `decision:maker:<key>`) of one of the person's keys. A person address resolves to the keys a filter by it matches for
  the caller (`person_identity.keys_of_address`), an email to the keys of every spelling an account holds verified, an
  inactive account's included (`person_identity.identify_principal`). Any other value, a name among them, is refused
  with `reason` `person_filter_format` before anything is read, so the refusal tells nothing about any person. A person
  no one identifies binds an empty tag list into the same statement and keeps no decision, so an unknown person and one
  with no decision answer alike. A lookup that fails fails the read: an empty page would read as a person with no
  decision. Neither filter keeps a decision whose sensitivity is `high`: each tag group is tested on the rows that are
  not `high` (`people_origin_sql`), since a list serves a `high` row without its value and so without its people tags
  (`decision_schema.without_people_tags`). A `tags` filter that names a people tag keeps no `high` row for the same
  reason (`people_tag_where`), whether it asks for any one of its tags or for every one, and neither do the tag
  conditions of a `memory.apply` filter, of a copy rule or of a `governance.declassify` filter that name one
  (`names_people`, which judges a tag once its combining marks are dropped, so a tag the store's case mapping may fold
  onto a people tag is judged as one). Under such a filter a list at another time names no key that is `high` in any
  version (`scope_reduction`), so its page judges and counts none. A read that names a person reports no store figures
  (`request_work.withhold_store_parts`): a `memory.list`, today or at another time, a `decision.precedents`, a
  `memory.proposals`, a `memory.apply`, a copy rule's evaluation or a `governance.declassify`, dry run or confirm, under
  such a filter; a `memory.for_file` whose `tags` name a people tag; and, under hard tags that name one, the read by key
  that `memory.ask` and `memory.brief` follow an entity with and the `anchor_first` and `recent_first` tiers of
  `memory.search`.
- **`origin`** keeps decisions whose `live` or `kept` lineage edges hold that origin: a semi-join of the row's
  namespace, identity and key on `loom.decision_sources`, the extractor's rows of the namespaces the read reads. An
  edge that names a proposal as its version is no source of the decision, as for the edge that speaks (above), so the
  edges' condition leaves out those whose one version is a proposal of the namespaces read. `recorded` keeps decisions
  with no such edge: those `decision.record` wrote, and mined ones whose sources are all gone. No origin tag is written:
  a tags-only write is a new memory version of every decision it tags. The row's key is held in `identity()`, so the
  edges filter the rows without going to the primary index: ClickHouse prepares a subquery's set for the index at a cost
  that grows faster than the set, and an origin's edges can be most of a namespace's decisions.
- **`since` and `until`** bound when a decision was said: its `valid_at`, else when it was written. `until` before
  `since` is refused (`DATE_RANGE_EMPTY`).

The `origin` a decision serves is its speaking edge's (above), not the one a filter kept it by: a meeting decision
restated later in a chat serves `chat` under `origin=meeting`, and a mined decision whose edges are all retired is
kept by `recorded` and serves the origin of a retired edge. A `kept` edge keeps its decision under its origin, yet
never speaks over a `live` one, even said later: a person kept the decision after that edge's document left every
read, so its quote can no longer be opened and the decision would read as gone while a source of it is still read.
A decision kept by a `kept` meeting edge therefore serves the origin of a `live` chat edge.

`memory.list` applies the filters in its page statement and in its counts, so `total` counts what passes. Its counts
are not cached under `origin`, since an edge changes state with no memory write. A filter sent with no `memory_type`
narrows the list to decisions and names it in `applied` (`field` `memory_type`, `served` `decision`, `reason`
`decision_filters`); one sent beside another type is refused with `reason` `decision_filters_need_decisions`. A list
at another time refuses the filters, which read today's edges and rows. A `known_version` poll under `origin` or a
person filter reads the page, as it does under `applies="ended"`: the namespace version does not move when an edge
does, nor when a person's keys do, which their records and grants in other namespaces and their account hold. The
counts under a person filter stay cached, since their key holds the keys the person resolved to.

`decision.precedents` hands the window to its memory search as `since` and `until`, and the people and the origin to the
search's statements as an internal field that is never a field of `memory.search`: the fact leg, the lexical legs, the
anchor pool, the key-match arm and the digest descent each apply them with the hard tag filter, so `top_k` counts the
decisions that pass. The heads the search found are then judged once more by the whole filter, since a leg that reads
other tables may add a row the filter did not reach: the people tags and the window on the heads as read, which under
the Postgres authority come from Postgres, and the origin from the edges of the extractor's heads, one statement per
namespace (`decision_sources.keys_of_origin`). Edges live in ClickHouse under both authorities, so neither check waits
on the memory projection. A leg reads the search copy, which holds no `high` row and no `sensitivity` column, so it
tests the people tags alone; the judgement of the heads as read keeps a head that reads `high` out of a person filter
(`passes`).

A server a release behind ignores the filters: `decision.precedents` answers with every decision and `memory.list`
with every row its other filters keep, and each names the filters in `ignored_args`; the SDKs raise their not-applied
error.

## Owners who left

An open decision whose owner's account was deactivated or removed waits for a new owner
(`server/memory/app/decision_owners.py`). The people who left are the users the
identity provider deactivated or removed over SCIM (`scim.inactive`: the cell's users,
and under the Postgres authority the org's own too). They are read once per SCIM scope at
a time, a read every org of the scope shares (under ClickHouse alone, every org), and kept
for `runtime_overrides_refresh_seconds` from when the read started; a read that fails is
never kept. Each one's person keys in an org are the keys of the email itself and of the
handle and verified emails of the one account it names, deactivated or not
(`person_identity.identify_principals`), so a decision whose write keyed its owner by that
email holds one of them; an email two accounts hold verified keys nobody, since the person
may be either. One directory statement resolves 1,000 people, and each statement's keys
are kept for an hour once it is read, so a refresh resolves only the people who left
since, and a statement that fails leaves the ones before it kept. The kept keys are
bounded (`memory.departed_keys`, five orgs' whole directory reads by default): past the
bound, the least recently used are resolved again at their org's next refresh, and
`process_cache_entries` raises it. An owner is matched by the keys its
`decision:owner:<key>` tags hold, never by a name. A decision is open while its row is
active and inside its time (not deleted, superseded, rejected, conflicted, expired or past
its stated validity, `valid_to`) and carries no `decision:outcome-known` tag, whatever its
date and whether a person confirmed it: `open_owned_sql()` in
`server/memory/store/decision_owners.py`, the one predicate of an open decision an owner
holds. A decision a labelled write stored in the namespace's derived shadow is left out,
since `decision.review` corrects no decision stored there. Every review kind reads active
decisions alone, so the review queue's `owner_inactive` rows are the decisions the
worklist kind counts; a conflicted one counts once settling its conflict leaves it active.
Each read of the predicate says whether it takes decisions whose sensitivity is `high`
(`with_high`): the gauge's count, which names nobody, takes them, and so does the
`owner_unadmitted` review kind, which judges an owner by its item's list. The worklist
kind and the `owner_inactive` review kind, which tell a caller that a decision's owner
left, take none: a worklist entry and a review queue row serve a `high` decision without
its people. Their statements bind the owner tags of the people who left: a list of the
review kind reports no store figures, and neither does a writer's worklist once the
directory holds a person who left with a person key
(`request_work.withhold_store_parts`). A read of a decision names `owner_inactive` in its
`review_kinds` on the same rows, and on no row it read without its `sensitivity`
(`decision_trust.owners_left`). The `owner_unadmitted` kind's read of the owned rows says
which are `high`, and the kind judges those by their item's list whether or not their
owner left, leaving the other rows whose owner left to `owner_inactive`
(`unadmitted_owners`).

- **The worklist kind `decision_owner_inactive`** lists, to a writer of the namespace,
  one entry per person and namespace: the count in `open_count`, the oldest decision's
  said time in `waiting_since` (its `valid_at`, else its write time), that decision's
  key, writer agent and id in `target_key`, `agent` and `ref`, and in `label` the
  owner's name as that decision's own active record quotes it, the record of its writer,
  since a record of the same key from another writer may name another owner. The entry
  names in `source_class` the class that name is read by: the copied class the decision
  is read by, from the class its record stores and the class of its writer's row, which
  the count statement reads with the row, and `imported` for an owner a source named (a
  `stated` or `field` basis, or none stored), whose name is the source's words on a
  decision of any class. It names none for an owner a writer or a person signed in gave
  of a decision written in Loom, or for a label that quotes no owner; the MCP fence
  wraps the label of an entry that names one. One statement per namespace counts the
  decisions by person: each row's owner tags are joined to the bound (tag, person)
  pairs, each list bound in as many parameters as one form field takes, so a decision
  tagged with two of a person's keys counts once and a directory of many people who left
  fails no read. The decisions are read under the caller's label condition, so each
  caller's call reads the kind on its own, and the rows of the namespace's derived
  shadow the condition lets in count in the namespace's entry. The kind's `total` is the
  number of entries, a floor (`capped`) when the directory holds more deactivated people
  than one read takes (10,000). A directory read that fails makes the kind unavailable: no
  answer claims that an owner left, or that none did. No `high` decision is counted, in
  the namespace or in its mirror, so none names an entry, and a person who owns only such
  decisions has no entry.
- **The gauge `loom.decision.owners_inactive`** counts, once each `decision_cascade`
  pass has stored its cursor and counts, the open decisions whose owner's SCIM user last
  changed longer than `memory_decision_owner_inactive_alert_days` ago (14 by default,
  live), which a deactivation or a removal does. A repeated deactivation, or a later
  change of a departed person's SCIM user such as a new userName or email list, starts
  the count again. It counts every org of the namespace directory the pass may take (one
  that is not suspended or being deleted), read once a pass, whether its decisions were
  mined or recorded through `decision.record`. Only the tags of the people who left that
  long ago are bound. It carries no namespace or org label, by the metrics' cardinality
  rule: the pass logs each org and namespace that holds such decisions with its count,
  the 20 with the most first, and the worklist names those that are not `high`. Like every
  org-wide read, it reads no derived shadow, so it counts each namespace's own rows. No
  org's count starts past 95% of the pass's deadline, so a pass whose ring stopped at its
  80% share still counts them, and each pass starts at the org after the last one the pass
  before read (the cursor's `owners_after`), so every org is read in turn. A pass past 95%
  of its deadline before every org is read counts the orgs it left in the pass's
  `owners_unread_orgs` and publishes the sum of the orgs it read when that is above 0, a
  floor, as the alert asks only whether any decision waits; a sum of 0 would claim the
  orgs left hold none, so it publishes nothing. A read that fails is noted on the pass and
  publishes nothing. The gauge goes quiet an hour after the last count published. A
  directory read past the 10,000 people it takes keeps the most recent departures and so
  leaves out those who left longest ago. That size lasts and no operator clears it, so it
  is not noted, which would fail every pass: the gauge adds the org's count as a floor,
  and the pass's `owners_capped_orgs` counts such orgs. `LoomDecisionOwnersInactive` fires
  when the gauge stays above 0 for an hour. The gauge counts a `high` decision too: its
  count names no owner and no decision. No worklist entry and no review queue row says
  that the owner of such a decision left: an audited read of the decision (`memory.get`)
  serves its owner.

A writer reviews each decision with `decision.review`, which reads it by the entry's
`ref` (`loom review show`). A decision stops counting once its own row's newest version
names another owner, as a correction of its `owner` writes, or as the writer that
recorded it writes when it records it again, as the same agent, user and session, with
its new owner, or once it is no longer open. A decision of the same key another writer
records is a row of its own and leaves the row it restates counted. Only a linked owner
counts: an owner stored as a name alone carries no people tag
([linked people](../features/tasks-and-decisions.md#who-decided-who-owns-it)), so no
departure counts its decision. A correction keys the owner it sets as `decision.record`
keys a sent owner (`decision_people_resolve.identify_sent`), so a linked new owner's tag
replaces the former one's. A caller takes part in a decision's item when one of their
verified spellings is among the emails the item recorded, or one of the person keys of
those spellings among the keys its participants carry (the turn map's `person_keys`) or
the speaking edge's `speaker_keys`, so a participant the item names by a linked upstream
id alone takes part too. One uncached read of the caller's verified tie gives both
(`decision_trust.caller_ids`, keyed by `person_identity.identify_tie`). `participant_mine`
matches a caller by the items they took part in, the decisions they confirmed, and the
decisions whose `decision:owner:` or `decision:maker:` tag holds one of those keys,
whatever the field's basis: a `self` decision maker carries a person's keys only when that
person recorded the decision or the server proved they made it, and either way they
decided it.

## The cascade

A mined decision answers for its document: once the document leaves every read, the
decisions mined from it alone go too, and a document restored within 14 days brings
them back. This is the extractor contracting its own rows (the belief-revision lens:
Contract), so the cascade touches only extractor decisions, and never a row a person
stood behind, except under a provider's terms, which keep no decision a person stood
behind and also purge, one hop, the rows any writer derived from such a decision
([terms causes](#terms-causes)). It runs in the
`decision_cascade` worker after the backfill, as a sweep over the edges rather than a
hook in each removal path: a document leaves through `knowledge.delete`, `bulk_delete`,
`move`, a sync's retirement, a source's removal, a TTL, an N-1 replica's delete or a
privacy removal, and one reader of the edges sees all of them, whichever build or
authority wrote the tombstone.

### Candidates

One statement per namespace (`decision_sources.candidates`) selects the keys with work, at
most 2,001 so a cut page is seen, fresh keys first (an own `live` edge whose document is
gone) and the rest in an order that changes every five minutes, so a cut never starves the
same keys. It joins the namespace's edges that are not `deleted` to the documents they
cite, the key's head (under either name, below) and the privacy records of the cited
addresses (a PR's description reads live), and selects a key when:

- an own `live` edge cites a gone document;
- a privacy removal reaches the key: an own `refused`, `retired` or `kept` edge, a `live`
  edge of a standing row that is not served, or an earlier edge in any state;
- an edge carries a privacy cause it has not acted on (the mark, below): one the cascade's
  own phase 1 stamped, an erasure's, or the governance pass's rolling leg's, which stamps
  `rolling_expired` on each markable edge citing a rolling source once the copy revision
  it cites comes due, state and keeper kept, and turns `live` an edge kept under that
  cause, and with that cause a due edge kept for another one
  ([rolling sources](source-governance.md#rolling-sources));
- a `kept` edge's document is live again, or the row changed since it was judged;
- an own `retired` edge's row is standing again, or its document is live again within
  14 days while the row is tombstoned;
- an edge is `retired` with cause `orphaned`: an admin's purge of a collection's orphaned
  decisions marked it ([the orphaned purge](#the-orphaned-purge)), and it stays selected
  on every pass until its purge writes the key's edges `deleted`.

Each arm selects only keys with work, and acting removes the key from every arm, so in
steady state the statement selects nothing: a key the cascade judged (`judge`, below)
records the head version on its edges and is selected again only once the row moves.

### Deciding

`lineage.decide` is pure (`server/memory/domain/lineage.py`): it takes the head, the
frozen reason (the frozen rule above), and each edge with whether its document is live
and the cause of a gone one, and answers one verdict: `retire`, `delete`, `keep`,
`revive`, `release`, `judge`, `drop` or `none`. Its rules, first match:

| Rule     | When                                                                                                                                                                                                                                             | Verdict                                                                     |
| -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------- |
| R0o      | An edge, own or earlier, carries cause `orphaned` and is not `deleted`.                                                                                                                                                                          | `delete` of the whole key, whatever the head, under a privacy cause if any  |
| R0       | An own edge is `refused`, or the row is marked wrong (`rejected`).                                                                                                                                                                               | `delete` under a privacy removal, else `judge`                              |
| R1, R2   | No row is left.                                                                                                                                                                                                                                  | `delete` under a privacy removal, else `drop`                               |
| R2p      | The row is tombstoned and the mark reaches it.                                                                                                                                                                                                   | `delete`                                                                    |
| R3       | The cascade tombstoned it, every own document is live again, an own edge was retired within 14 days.                                                                                                                                             | `revive`; `none` while another writer holds the key (R3r)                   |
| R3p      | The row is tombstoned and every own document was removed, one for privacy.                                                                                                                                                                       | `delete`                                                                    |
| R4w      | Another hand tombstoned a row resting on a rolling copy (its window tag), an own edge `live`.                                                                                                                                                    | `retire` with no memory write                                               |
| R4       | Another hand tombstoned it.                                                                                                                                                                                                                      | `drop` (own `live` edges only; a PR edge stays)                             |
| R5       | The cascade's tombstone is in, every own document is gone and an own edge is still `live`.                                                                                                                                                       | `retire` with no memory write                                               |
| R6p, R6  | A standing row that is not served (superseded, duplicate).                                                                                                                                                                                       | `delete` under privacy; `release` once its documents are back; else `judge` |
| R8       | Served and frozen, every own document gone or the mark reaches it; or an own document gone and the own edges mark a person's restore (one `kept` for it, or every one `retired` with no document restore's stamp). Not under a provider's terms. | `keep` with the frozen reason; a restore the own edges mark comes first     |
| R9       | Served, not frozen or under a provider's terms, every own document gone with one removed for privacy, or the mark reaches it.                                                                                                                    | `delete`                                                                    |
| R10      | Served, every own document gone.                                                                                                                                                                                                                 | `retire`                                                                    |
| R11      | Served, every own document live, an own edge `kept` or `retired`.                                                                                                                                                                                | `release`                                                                   |
| R12, R13 | Otherwise.                                                                                                                                                                                                                                       | `none`                                                                      |

R0o answers before the frozen read, so no author is read for it, and its delete takes the
whole key through the decision purge, never the version-by-version plan, which runs for
privacy causes only: an admin's purge of decisions no one can read keeps nothing a person
stood behind. The acting pass's mark leaves an edge that already carries the cause, so a
key waiting on its purge costs no edge write a pass.

A decision that still has one live own document stays. Only own edges decide the
document set: an earlier incarnation's edge is a record, and counts only through the
mark (`M`): a privacy cause on it, or a privacy removal of its document, purges the key
whatever its row cites now, since the row's words may repeat the removed text. A row
written by an agent other than the extractor under the same key (`other_writer`) is
never revived over.

Once every live server keeps one record per mined decision, a served decision that a
removal reached in part is judged version by version before these rules act on the
whole decision ([a removal, version by version](#a-removal-version-by-version)).

The head these rules take is the row the decision's readers are served
(`decision_cascade._where_stored`). Every key is read under both names, at one statement
more a batch, fewer than the reads that would tell whether the org may hold a labelled
row. The head is the key's newest row under the namespace's name, or, where that
name holds none or holds the tombstone a move left (`labels.SUPERSEDED_TRACE`), its newest
row under the key's other name, the derived shadow a labelled write stored it in, unless
that is a move's tombstone too. The frozen rule reads that row, and its author is the
actor of the first version holding its content, under the namespace's name first, since
the versions there came before the move. A decision's row stored there takes no new
version (`labels.refuse_kind_row_in_shadow`), so once a removal reached one of its own
edges or documents it is judged whole, and no version plan moves its row
(`decision_cascade_acts.judged_whole`):

- while a person or a process stands behind it (a pin, an attestation, an edit, a recorded
  outcome) and the cause is not a provider's terms, it stays (R8), its own edges at the
  removed documents written `kept`, with their quotes emptied under a privacy cause. Under
  a privacy cause its versions first take the steps of a version plan that leave the row
  (`decision_cascade_acts._settle_apart`, once every live server keeps one record per
  mined decision), and the edges are written `kept` once those are done: while they wait,
  the edges stay in their state, emptied of their words, so the key is selected again. Its
  records and its memory versions from before the move stay under the namespace's name,
  where `memory.history` serves them (its rows, its `decision_versions`, and
  `memory.chain`'s version ends). The plan keeps the active version by the row's reason,
  so the kept versions are restamped without the people fields the removed author's source
  gave them and settled with no row move, and the versions a removed source supported are
  purged, past the protection rule and under the decision's review lease, the purge
  waiting while the mutation tables are behind. Before that purge, the row's own history
  under the shadow's name (an earlier build's revisions there) loses the memory versions
  that state a text the plan takes, the row's own text, in either stage form, and the
  texts of the versions that stay kept, so its live version is never among them; while
  such a version is left, the purge waits. No version is stripped for its remaining
  sources to state again, which would write the row: such a version is purged. The row
  keeps its people tags;
- otherwise, under a privacy cause, the cascade's tombstone under the shadow's name takes
  it out of every read and the purge takes it whole;
- otherwise, with no privacy cause, its own edges at the gone documents are dropped and
  the row stays served with the rest, as the move's tombstone under the namespace's name
  is judged (R4): no retire tombstones it, so a revive has nothing to restore.

Where the namespace's name holds any other row, standing or tombstoned, and the shadow a
served one (a supersede that failed), the namespace's row is the head and the shadow's is
beside it (`Batch.beside`). The head is judged by its own reason. A person or a process
behind the row beside keeps that row alone, unless a provider's terms took a source
(`decision_cascade_acts._keeps_beside`): a privacy plan leaves that row served and redacts
from its history only the memory versions that state a text the plan takes, the row's own
text kept in either stage form, the words the person stands behind, both forms read from
the row's own text, which no strip or rewrite of a record changes (`_redact_kept_there`).
A delete tombstones the head alone, and before its purge that row's history loses the
memory versions that state the text of any of the decision's records (a stripped one
states none), in either stage form, or that of any of its memory versions under the
namespace's name, the row's own text kept alike (`_redact_kept_whole`, over
`decision_purge.whole_texts`). Those are read from what only the purge deletes
(`decision_purge.stated_by_key`: the records whatever their status, since the head's
tombstone closes the active record, and the memory versions), so a later pass reads them
as the first did. While such a version is left, or a read or the redaction fails, the
purge waits and the key keeps its mark, so a later pass redacts and purges it; a version
refused as the row's live head ends the wait, as in a plan's redaction. The purge then
takes the namespace's name alone, as the expiry's does after the same redaction
([re-derivation](#re-derivation)), the key's records there with it, so `memory.history`
lists no decision version for the row kept in the shadow. That purge also writes every
edge of the key `deleted` (`purge_decisions`' `kept_there`, the expiry's alike), so the
row kept in the shadow leaves the cascade: no later removal of a document it cites reaches
it. The purge writes why the row stays to `kept_by` of those edges (`purge_decisions`'
`kept_there`): a restore the row's own `kept` edge records, whatever reason comes first (a
person may restore the row and then pin it), since the row itself cannot show it, else the
reason the row shows. The lineage worker's residue pass keeps a row whose restore is marked
while it is served and purges it once the person deletes or rejects it, as the cascade
does. It judges any other kept row from the row at each turn, so a row whose pin is
removed goes at its next turn, as R9 deletes a row once nothing freezes it ([residue in
the derived shadow](#residue-in-the-derived-shadow)). With no one behind the row beside,
or under a provider's terms, a delete tombstones both rows and its purge takes both names
([the decision purge](#the-decision-purge)).

A privacy plan that purges, strips or scrubs takes under the shadow's name the texts of
the versions it purges or strips (stripped for their remaining sources to state again),
each as decided and as proposed, since the stage rides the row's tag and not the record
(`VersionRead.statement_hashes`), and those of the memory versions it scrubs under the
namespace's name (`VersionPlan.scrub`, which keeps the versions an earlier pass read as
holding a stripped version's words, so a strip that emptied the version's statement on a
pass that found the mutation tables behind does not hide them), and none that a version
that stays states. Where the shadow holds a row of the key, the versions there stating
those texts are read once (`decision_purge.stating_under_other_name`), and each take of a
row is judged against the same texts the redaction there matches. The row beside, when it
states one of them, is tombstoned before the plan's settle, and the plan then purges the
key under the shadow's name alone before its own purge, on every pass until the residue
check there reads clean, whether or not a row there was read
(`decision_cascade_acts._take_beside`, `decision_purge.purge_other_name`), as it does
where the shadow holds only history; a cascade tombstone under a privacy cause there, an
earlier pass's, owes that purge whatever the plan. That purge deletes the row at once, but
the delete of its history can wait for a later call (while entity rows remain, or while a
writer's mutation runs), and the next pass reads no row there. Until the residue check
reads clean, the plan's purge and edges wait, so the key is selected again, as the whole
decision's purge holds a key whose history is left. A shadow with nothing of the key reads
clean at once. A served row beside that states another text, a version the plan keeps,
stays served, and only the memory versions of its history that state a text the plan takes
are redacted, as below.

Where the shadow's newest row of the key is neither the head nor beside it, the tombstone
a move back to the namespace's name left, another hand's (a person's `memory.delete` of
the copy they kept there), or a live row in a status the cascade does not judge
(`rejected`, `superseded`, `duplicate`), no verdict judged it, and its history holds the
versions of the time the decision lived there, a person's edits among them
(`Batch.unjudged_there`). A privacy plan that takes a text there redacts only the memory
versions there that state one, as its own purge redacts them under the namespace's name
(`decision_purge.redact_other_name`), and the row and the rest of its history stay. A live
such row that states a text the plan takes is one no one stands behind: it is tombstoned
first with the cascade's retire trace, since a redaction refuses a live head's version,
counted `retired` with a `retired` audit subject that carries that row's label, and under
that trace it stays a row no verdict judges. The redaction's mutations finish before its
call returns, and a read after them tells whether any such version is left unredacted;
while one is (a mutation that ran past its call), the plan's purge and edges wait. So does
a version the redaction could not name, one whose write has not reached ClickHouse's
history: under the Postgres authority a write returns once its commit is in, and the
publication that carries its rows to ClickHouse may finish later, so the tombstone's
version may be missing from the reads of ClickHouse's history that find the versions to
redact and name them. The version of the row there, as read under the shadow's name, joins
the redaction on every pass on which the row states a text the plan takes, its tombstone's
once the cascade retired it, so the wait lasts until that version reaches ClickHouse's
history and is redacted, however many passes the publication takes. A version the
redaction refuses as the row's live head, which only a head written there since the read
can be, ends the wait: the plan completes, the version stays in the shadow, and the pass
counts it `other_name_refused`, logs the key and notes a failure.

The candidates statement judges each key by the head a verdict judges, read under both
names (`decision_cascade._where_stored`): the namespace's row, or where that is missing or
a move's tombstone, the row under the shadow's name, unless that is a move's tombstone too.
So every arm treats a decision kept by its row in the shadow as one stored under the
namespace's name: its `kept` edge selects the key once that row changed since it was judged
(an unpin writes a new version) or the edge's document is live again (R11), and under a
privacy cause it is left out while that row is served. Such a key is left out once its
keep wrote its edges `kept`, which the keep does only once the row's versions settled
(`_settle_apart`); until then, and when a step of the settle fails, its edges keep their
state, emptied of their words, and the key is selected again. A keep that waits for the
mutation tables or for the row's history is counted as a purge that waits
(`purge_waiting_since`).

### Causes

Each gone edge gets one cause (`decision_causes.py`), first match: the edge's own privacy
cause; a privacy removal record of the gone head's `doc_id` (any document's when no row
is left); the address's move audit row (`moved`), else its newest delete row when someone
other than the sync wrote it (`deleted`), each counted only for that tombstone: a move's
row from the tombstone to 60 seconds after it, a delete's from 60 seconds before it; a
restorable removal record of that `doc_id` (`source_retired`, `store_retired`,
`copy_expired`: a sync's retirement records one, which names its cause before its delete
row does); the sync's own delete row (`store_retired`); any other tombstone (`deleted`);
no row: `ttl` where documents expire, else `unknown`. The audit rows come before the
record because a restored document keeps its `doc_id`: a person's delete whose row the
cascade is served answers `deleted` after a restore, never the cause of the retirement the
restore undid. A delete's row is filed under the namespace, so it counts for a document
cited under the namespace or its derived shadow; a move's own row counts only for the
name it left. The cascade runs with no caller, so it is served no audit row that carries
a label, and it reads no event of a tombstone whose candidate rows carry more than eight
distinct label lists (`deletions.LABEL_LISTS_MAX`): such a tombstone takes the rules
after the audit rows, so a person's labelled delete after a restore answers the cause of
the retirement the restore undid. A `deferred` privacy record is never a privacy cause:
a held document stays restorable, and its decisions retire like any deleted document's.
`excluded` is a cause only the deleted list reads (`knowledge.list` `deleted_only`).

### Acting

- **Retire** tombstones the row with trace `decision_cascade:<cause>`, exactly over the
  head it read, with no content refusal: a restored or re-uploaded document is mined
  again. Own edges go `retired` with the version tombstoned as `judged_version`.
- **Keep** writes `kept` with the frozen reason each own edge whose document is gone or
  that carries its own privacy mark, and each earlier edge the mark names, with its own
  cause; under a privacy cause their quotes and check flags are emptied (section and
  address stay). An own edge whose document is live follows the document: a `kept` or
  `retired` one goes `live`, and a `live` one stays as it is. So a row kept only because
  an earlier edge's document was removed for privacy keeps the quotes of its own edges
  at live documents, and no arm selects the key again until the row moves; an own edge
  at a gone document takes that privacy cause and loses its quotes.
- **Revive** restores the row through `memory.restore` and turns its retired edges
  `live`. **Release** turns kept and retired own edges `live`. **Judge** records the
  head version on own edges. **Drop** deletes own `live` edges, each up to the version
  read; under R4 it leaves a PR edge
  ([pull request descriptions](#pull-request-descriptions)).
- **Delete** runs in two phases. Phase 1, in the same pass and never gated: every
  unmarked `live`, `retired` and `refused` edge of the key, own and earlier, is stamped
  with the privacy cause (state and `changed_at` kept), then a standing row is
  tombstoned with trace `decision_cascade:privacy:<cause>`, so the decision leaves every
  read at once and no person can restore it. Phase 2 calls `purge_decisions` with the
  vector copies left to the purge window, due 22 hours after the privacy record (or
  after the phase-1 tombstone for an erasure's mark). While `mutations_behind()` says a
  table holds two unfinished mutations, phase 2 waits for a later pass; the stamped
  cause keeps the key selected. For a provider's terms phase 2 first purges the rows
  derived from the decision ([terms causes](#terms-causes)).

Every edge write passes the edges as read, versions included, and lands only over that
version; a short answer leaves the key for the next pass. Each action writes one audit
subject (`decision.cascade`) with the memory id, the action, `reason:
source_removed:<cause>` or `source_restored` (`deleted_in_window` for R4w, which follows a
person's delete, not a source's removal), and the address's hash, never the address.
A terms delete also writes one subject per derived row it purged, with
`reason: derived_from:<cause>` and the memory id only when one was read
([terms causes](#terms-causes)). A worker pass writes the subjects under the actor
`worker:decision-cascade`; a restore made by a request (`knowledge.restore`) writes them
under the caller. Each subject of a pass carries the label of the decision's head as the
pass read it, so a reader the decision's removal entries hide is not served the row,
whether or not the act wrote a memory row. A subject of an act that wrote something of the
key under the shadow's name (a row there tombstoned or retired, a version there redacted,
the purge there run while a row stands there, or a delete that purges both names) carries
that row's label too; one of an act on the head alone does not, a redaction there that
found nothing to redact included, so whether a reader of the namespace is served it does
not turn on a row that reader may not read (`Batch.labelled`). A subject about a key whose
head the pass did not read leaves the document's namespace and address hash out and
carries no label, so the record of a purge confirmed on a later pass stays listed and
names no document ([audit rows of labelled rows](labels.md#audit-rows-of-labelled-rows)).
A restore's subjects take the label of the row it restored.

A revive goes through `memory.restore`, so a row whose text a person refused since (a
deletion's content refusal or a blacklist pattern) or redacted since stays tombstoned
with its edges `retired`, and is tried again only while the restore window lasts.

### Terms causes

A provider's terms (`removals.TERMS_CAUSES`: `rolling_expired`) bound everything the
source's text produced, not only the extractor's decisions. Two rules follow, and they are
the exceptions to the rule that Loom deletes only what its writer asked to delete and to
keeping every decision a person stood behind; they hold for these causes alone.

- **A confirmation keeps nothing.** A person's confirmation, pin or restore is not the
  content owner's permission, so under a terms cause the keep R8 does not apply
  (`lineage.decide` passes `terms` to `_served`): a decision a person confirmed, pinned or
  restored is deleted like any other (R9). A terms cause on any of a key's edges decides
  it, whatever other privacy cause an edge before it names (`lineage.privacy_cause`), and
  the delete is the terms cause's, so the derived rows go first. Every other privacy
  cause, a person's own removal included, still lets a confirmation keep the row, but only
  until the terms reach it: once the copy revision a kept edge cites comes due, the rolling
  leg writes the edge `live` with `rolling_expired`. A rolling source is mined only once
  an admin turned mining on for it, and its admin is told that its decisions purge with
  its window, confirmed or not ([rolling sources](source-governance.md#rolling-sources)).
  A source with an org admin's terms attestation is not rolling, so its decisions follow
  every other source's rules.
- **One hop of derived rows.** Before phase 2 purges a decision deleted for such a cause,
  `decision_cascade_acts.purge_derived_of` purges the rows any writer derived from it,
  one hop. Every other privacy cause purges the extractor's decisions only.

The derived rows are read and purged as follows.

- **Which edges.** The live edges into the decision's key (`operator_edges.edges_into`)
  are read, and each counted `derived_from` edge is followed (`upstream.counted`: not
  tombstoned and not a run's reflection), a key of the batch included. A `depends_on`
  edge is not followed, nor an edge into a derived row: what was derived from a derived
  row is its own writer's business.
- **Only this decision's.** A decision key is logical, so an edge declared before the
  decision's head was created (compared in whole seconds, an edge's write time) was
  derived from an earlier decision at the key and is not followed, and at a followed key
  only a writer whose rows were written since the head was created is derived: its last
  write that is no other hand's delete (the cascade's own privacy tombstone counts), or
  for a promoted row its last promotion. A key whose head the batch did not read follows
  no edge: either its purge deleted the head, which it starts only once the derived rows
  are gone (a retry), or another removal took the head first and left what was derived
  from it.
- **Which rows.** Every identity holding a row at a followed `from_key`, found in
  `loom.memory` and `loom.memory_versions` (a tombstone, an older version and a row whose
  heads an earlier pass already removed included), the namespace's promoted row at the key
  with its history, and under Postgres the authority's memory and shared heads. The memory
  rows and heads are read under the namespace's name and its derived shadow's: a labelled
  write stores its row in the shadow, while the edge naming its key stays under the
  namespace's name. The extractor's row at a key the same call purges is that decision's
  own and is left to it; where that decision's purge leaves its row in the shadow, which a
  person or a process stands behind, that row is kept at the key. Each live row first
  leaves every read: a memory head by the cascade's tombstone; a promoted row by a demote
  under the cascade's actor. The tombstone leaves the key's procedure runs to the purge.
  `decision_purge.purge_derived` then removes them ([the decision
  purge](#the-decision-purge)), one call for the rows under each name, and a second for a
  row whose move's tombstone under a name called after its own read clean after its call.
  Every other row found at the keys, under either name, is kept: one not derived, one past
  the pass's budget, one that did not leave reads. A derived row's identity under the
  other name whose head there is the tombstone a move left (the history a labelled write
  left under the namespace's name when it stored the row in the shadow, or a move back
  left in the shadow) is the same memory under the same id: it is not kept, it goes with
  the row whenever it was written, and the pass's budget takes or leaves the two together,
  as it does two served rows of one writer and key under both names. It goes first: the
  row, out of reads, waits until that history reads clean, since the history's mutation
  runs after its call and may be held back, so that no later pass finds that history with
  no derived row to find it by. The row goes on the same pass where the history reads
  clean after its call, and on a later one otherwise. A write records a row's procedure
  runs, learning candidates, suggestions and corrections, and an ask its cached answers
  and precedents, under the namespace's name whichever name holds the row: the cached
  answers and precedents citing the keys, the learning candidates, the runs of a key taken
  whole and the suggestions go first, once for the rows of both names
  (`decision_purge.purge_key_derived`), and each call takes the row's other runs and its
  corrections there; a row kept under either name keeps what it shares. The copies of a
  row, its transcript chunk links among them (a labelled capture stores its chunks and
  their links in the shadow), go under the name that holds it, beside the rows kept there.
  A purged procedure's runs go by its agent and session, unless a kept row at the key has
  both, and its corrections and suggestions by its identity, unless a kept row has the
  same. A key where no row is kept under either name is taken whole, and only such a key
  loses every procedure run, its learning candidates and the suggestions naming it. The
  key links and graph rows go at a key no other row holds live, and the cached answers and
  precedents citing a key go whatever is kept there.
- **Another terms decision.** An extractor decision found as a derived row whose own
  edges carry a terms mark that no delete has acted on yet is left to its own cascade,
  which purges what was derived from it first; the decision derived from it waits for
  it. A keep clears the mark. Decisions derived from each other, directly or through
  other decisions such a mark carries, would each wait for another for good, so none
  waits: when a decision of the call derives, along counted `derived_from` edges through
  marked decisions, from the one it found, that one is left to its own cascade as a
  decision of the same call is, and the call goes on. Its reads follow the edges out of
  the call's keys one hop at a time.
- **Order.** The decision is purged only once every row derived from it is gone: a pass
  finds none, or every row it found read clean after its purge. A row left keeps the
  decision for the next pass, which reads its edges and the history again. A memory gets
  one audit subject, by its served row, on the pass whose purge deleted that row's memory
  head or promoted row (a tombstone included): its `memory_id` (for a promoted row, the id
  it was promoted from, left out when no source row was read), action `deleted`, reason
  `derived_from:<cause>`, and the hash of the decision's first gone document. A memory
  whose rows under both names go on one pass counts once in `derived_deleted`: a move's
  tombstone is audited by the row it moved, and a served row under the name called second
  is not audited again. The budget takes both or neither, but a stop or a failed group
  between the calls leaves the second to a later pass, which audits it again. A promoted
  row and the row it was promoted from, which carry one id, each get their own. A later
  pass that finds the row again through its history, while that history's mutation runs,
  purges it again without a subject.
- **Cost and failures.** A pass purges at most 50 groups of derived rows
  (`DERIVED_GROUPS_PER_PASS`), a group being at most 500 keys of one writer under one
  name, the namespace's groups counted first, so a writer with more keys counts as several
  and the last writer taken may give only its first keys; the rest wait with their
  decisions. The suggestions and the key tables go once per derived purge
  (`purge_derived_of`), before its per-name calls, each statement binding as many keys as
  one form field holds. The mutations of the rows of every writer go once per call, after
  its groups and their residue checks, so however many writers derived rows from a
  decision, the pass after the one that deleted them finds none once the history's
  mutation is done, and one whose ids hold entity rows a pass later, since its history
  waits for their mutation: the decision is purged on that pass. A table running another
  mutation defers it a pass more. The pass's stop is checked before each row leaves reads,
  before those statements and between groups. A row whose tombstone or demote is contended
  waits quietly for the next pass, and one whose step or group fails is logged and noted
  without keeping the other rows back.
- **No wait for its own demote.** Under the Postgres authority a purge waits, inside its
  fence, for every run that may still send a row it removes, and that wait can outlast the
  fence. So a demote deletes its `shared.publish` job once its inserts were answered
  ([storage layout](storage-layout.md)), and the purge that follows in the same pass finds
  no run of it to wait out. A demote whose send failed, or an insert of which may have been sent
  twice after a dropped connection, keeps its job, and its row waits for a later pass.
- **Reach.** An edge names keys, not identities: a writer allowed `memory.link` in the
  namespace can declare another writer's key derived from a decision, and that writer's
  rows written since the decision's head was created are then purged with it. And an
  extractor decision found as a derived row while its own removal for a provider's terms
  is not yet marked is purged as a plain derived row, so the rows derived from it are
  left to their writers, and its own edges, which quote its own document, to its own
  cascade, which drops them once that document goes.
- **Rolling upgrades.** The step, like the rule that keeps no confirmed decision, writes
  no new shape, so it needs no fleet gate and runs from the build that ships it. An older
  build's cascade keeps a confirmed decision under a terms cause; once every live process
  runs the build, the rolling leg writes each such kept edge `live` again, and the
  cascade purges its decision. A build without the step purges a terms decision's own rows
  only, and nothing looks for the rows derived from a decision purged that way: the
  `deleted` edges it leaves name no writer, and a later decision can be mined at the
  same key. A derived row a build with the step took out of reads but had not purged
  yet stays out of reads on such a build, and its history stays until an erasure or the
  retention window removes it.

### Sweeping

A namespace is swept when its write mark moved, the newest version or row count of the
documents its edges cite moved (`document_fingerprints`, one read per org), its last
sweep left work, or six hours went by; otherwise it costs no statement. The fingerprint
moves on any document write, an upload or upsert included, and the write mark on any
memory write, so a namespace with ongoing writes runs the candidate statement every
pass. A sweep reads at most 2,000 keys in batches of 500. A cut page or a key left (a contended write, a
deferred or unconfirmed purge, an author not read) keeps the namespace behind, swept at
the next pass whatever its fingerprint; a cut page also marks the pass behind, so the
supervisor runs it again after `decision_cascade_behind_interval_seconds`. The
namespace's derived shadow is read on a schedule of its own, for the rows a purge of the
namespace's name alone left there ([residue in the derived
shadow](#residue-in-the-derived-shadow)). `decision_cascade_enabled` (live) off stops the
cascade and that read at the next pass; the backfill goes on.

### Restore

`knowledge.restore` of a document restores, after the document, every decision the cascade
retired from it alone within 14 days (`decision_lineage.restore_for_document`) whose row
the caller is served (below), at most 200 in key order: `decisions_restored` counts them,
and `decisions_not_restored` says why the others whose row the caller is served stay
(`expired`: retired more than 14 days ago; `replaced`: a newer row or another writer's
holds the key, or a person deleted, blacklisted or redacted its text since). A restore
that fails counts in neither and notes the degradation `decisions_deferred`; the worker's
next pass revives the row only once every own document is live, within the window and
while `decision_cascade_enabled` is on (R3). An earlier incarnation's edge restores
nothing, and a privacy-marked edge is never restored. A decision restored on its own
(`memory.restore`) while its document is gone is kept with `kept_by = restored`. A
decision whose row is served already while its own edges mark a person's restore (every
one `retired`, as `memory.restore` leaves them, or one kept for it) is left as it is, its
edge `retired`, and counted in neither, nor in `knowledge.list`'s counts: the cascade's
next pass keeps the restore on the edges (R8), and releases them once every document is
back (R11). One read of the edges of the served rows a `retired` edge at the document
names tells them apart (`_restored_rows`). A row a restore of another of its documents
brought back marks no restore: its edge at this document is turned live, and it counts as
restored. Brought back before this restore's read, the row reads served; brought back
after it, the row is found served (below), and another own edge that is `live`, or that
carries that restore's stamp while its live write is still to come, tells it from a row a
person restored (`_another_document_back`: one read of the key's edges, made only then).

Each decision is restored under its review lease, taken without waiting: a busy lease
defers the decision before anything is written, noted in `decisions_deferred` as a busy
decision the cascade's next pass restores once all its documents are back, so a restore
of 200 decisions adds no wait for leases. Its edge at the document is first stamped
`kept_by = document` (`lineage.DOCUMENT_RESTORE`, on a `retired` edge, its state, cause
and `changed_at` unchanged), then its row restored, and the edges of the rows back are
turned live in one write over the stamped versions, which clears the stamp. A `retired`
edge with the stamp marks no person's restore (`lineage.restore_marked`), so a restore cut
short between the row and that write leaves a row that answers to its documents: while one
is still gone the pass leaves it, under the privacy mark R9 purges it, once every one is
gone again R10 retires it, and the document's next mining, or R11 once every document is
back, turns the edge live. A stamp that does not land restores nothing
(`decisions_deferred`). A restore that does not bring the row back clears the stamp again,
and so does one that raised while the row, read again, is not served; one that raised
after the row was written keeps it. The cascade's revive (R3) takes the review lease
before it restores the row and stamps and clears the row's own `retired` edges the same
way. A process that stops between the stamp and the row's restore leaves the stamp on a
tombstoned row: the next pass that leaves the key as it is clears it under the lease,
while the row, read again, is still that tombstone (`decision_cascade_acts._nothing`). A
person's `memory.restore` that undeletes the row clears the stamp on the row's own
`retired` edges first, whether a pass ran or not, under the key's write lock and before it
writes the row (`decision_lineage.clear_person_restore`: one edge read with sequential
consistency), so those edges mark that person's restore. No pass clears a stamp on a
served row while one of its documents is gone, so a failed read or write of the edges
refuses the restore with nothing written, and an edge rewritten since the read answers 503
`OVERLOADED`: the retry clears the stamp, and a decision's restore is refused while its
lineage cannot be read. A restore that fails after the row is written has cleared the
stamp already, and its retry finds the row live. The restores a document's restore makes
itself (`restore_row`, marked by a context variable) clear none, and a restore of a row
already served does nothing, so a restore cut short after the row was written still
answers to its documents. While build N-1 serves, its `memory.restore` clears no stamp
([rolling upgrades](rolling-upgrades.md#the-rules), rule 1461).

A person's restore and a document's restore of the same row are ordered by the key's write
lock: its process lock and, under ClickHouse, its lease across processes; under the
Postgres authority the lock takes no lease across processes, and the commit check, which
lands each write only over the head it read, orders them. A person's clear that lands
after a document restore's stamp moves the edge's version, so that restore's live write
misses and the row reads as the person's restore. A document restore whose stamp lands
after the person's edge read finds the row served:

- Its own `memory.restore` runs after the person's row is written and finds it live.
- Under Postgres, when the person's commit lands first, the document restore's commit is
  sent back (`HeadChangedError`, with nothing written), and `restore_row` makes its
  `memory.restore` once more, which finds the row live.
- Under ClickHouse, a `memory.restore` of a live row whose undelete left its search row
  deleted brings that search row back under the key's lock, after checking again there
  (`restore._restore_live`). The person's restore, which holds the lock between its row and
  its search row, ends first. The `memory.restore` a document's restore makes answers such
  a row found live even when it does bring the search row back, as after a person's search
  row that failed: that undelete was another call's.

Two paths keep such a stamp on the person's served row, which then answers to its
documents: a `memory.restore` of the document's restore or of the revive that raises while
the person's row reads served (the key's lock busy past its wait, the lease store down, or
a second `HeadChangedError`) keeps it (`_clear_unless_back`, `_clear_stamps`), and so does
a process that stops between the stamp and its restore's found-live rule, since no pass
clears a stamp on a served row while a document is gone.

Such a restore, which read the row tombstoned with its edge unstamped, clears its stamp and
counts the decision in none, as a row a person restored
(`decision_lineage.clear_served_stamps`), unless another own edge marks a document's
restore (above). The revive clears its own the same way when it finds the row served,
unless an own edge it read carried a document restore's stamp: that restore brought the row
back and let the review lease go before its live write, which misses the version the
revive's stamp moved, so the revive turns the own edges live itself and counts the row
restored. That clear is strict, since no pass clears the stamp while a document is gone:
one that fails is noted (`decisions_deferred`, or the pass's failures) and leaves the row
answering to its documents. A clear that writes short, on an edge rewritten since the
stamp, reads the row's edges again with sequential consistency and clears each that still
carries the stamp at its new version: the person's clear moved it, or a privacy mark
(`mark_source`, which keeps `kept_by`) rewrote it with the stamp on. One that moves again
fails, noted the same way.
While build N-1 serves, its restores answer these races as before
([rolling upgrades](rolling-upgrades.md#the-rules), rule 1468).

A person's restore whose clear landed and whose row write was then refused or failed (a
blacklist refusal, a failed insert, a cancelled request) leaves the row tombstoned with
the stamp cleared, as `_nothing` leaves it, unless a document restore is between its stamp
and its row, which the person's restore does not wait for since it takes no review lease.
After a failed insert or a cancelled request that restore's row lands, or under Postgres
commits first and sends the person's back, and its live write misses the version the clear
moved: the row reads as the person's restore although the person's call failed, a restore
the person did ask for. After a blacklist refusal the document restore's own
`memory.restore` refuses the same text, and the row stays tombstoned.

`knowledge.inspect` `decisions_of` previews what removing up to 50 addresses would do:
per address, the decisions mined from it alone whose row the caller is served that a
removal would retire or delete (`decisions_unfrozen`) and those it would keep
(`decisions_frozen`). The namespace report's `cascade`, `knowledge.source.inspect`'s
`cascade` and `decisions`, and `knowledge.source.list`'s `cascade` count the cascade's
edges by state.

`cascade` takes an edge only while the caller is served its decision's row, read by key
and id under the caller's scope of the namespace and its shadow: an edge is served only
with that row, so counting it serves it ([cascade counts](labels.md#mined-decisions)). The
tombstone a move into the shadow leaves under the namespace's name
(`labels.SUPERSEDED_TRACE`) is plain whatever label the moved row carries, and the
decision's edges stay under that name, so the tombstone never stands for the decision: an
edge whose decision the caller is served only that tombstone of, one a move stored in a
set of the shadow the caller does not read, counts as no edge. The memory retention window
takes each row by the window of its own name, so it may remove that tombstone while the
row the move stored stays; the edge still counts as no edge. A purged decision has no row:
its `deleted` edge counts by the label its purge recorded
([the decision purge](#the-decision-purge)), while the caller's condition on the
namespace's own rows admits it. A label that names another namespace (the key's other
name, which a move's tombstone or a row the purge read there records, or the namespace a
move of decisions copied the edge from) counts for no caller. The `deleted` edges a
decision move's own clean-up writes (cause `moved`, `lineage.MOVED_CAUSE`) count for no
caller either: the decision lives on in another namespace, or held no row here already.
A key keeps one address-less row per document namespace, and the clean-up writes none
where that row records an earlier decision at the key purged for good, so that deletion
still counts. A move copies no `deleted` edge, so the namespace it writes to counts none
of the deletions made where it read: each counts once, in the namespace where it happened.

A caller whose scope leaves no row of the namespace out counts every other edge, those
whose decision has no row to judge under either name included: an earlier incarnation's at
a key a later decision holds, one whose rows the memory retention window removed, and a
purged decision's `deleted` edge whose label is not known (purged before the purge
recorded labels, by a build that records none, or by a purge that found no row of the key
under either name but a move's tombstone under the other name). In an org that may hold a
labelled row, its statement tells those apart from an edge whose decision has a row it is
not served by reading the key and id's rows under both names without the label condition,
as `labels.key_pair` does. An edge with no row whose purge recorded a label, which the
purge's fence does before its deletes, counts only as its `deleted` edge will: not where
the label names another namespace, so a decision whose rows a purge took from the shadow
counts for no caller while its edges wait for the confirm. For a caller whose scope leaves
rows out, an edge whose decision row carries a
[removal entry](labels.md#reading-labelled-rows) it does not hold counts as no edge, and so
do those with no row to judge and a label not known. The scope and the org alone decide
the form of a `cascade` statement: in an org that holds no labelled row no row is in the
shadow and no label names one, so a caller whose scope leaves no row out reads the edges
alone. `decisions` has one form for every caller: a live
edge counts only while its decision's live, decidable row is one the caller's scope
admits. `kept_edges`, behind the curator's citing check, lists the kept edges of decisions
whose row the scope admits the same way. A read of the decision rows takes a row before
the condition leaves it out, so the scope and the org decide before each of these reads
whether the request holds its store figures back.

A caller is served a decision's row when it may read the decision's namespace and its
label scope admits the row: a mined decision can carry a removal
([mined decisions](labels.md#mined-decisions)), so once the removal's rule lapses, a
reader who lacks the removed namespace is not served it, whatever its role on the
decision's namespace. The restore counts, the decisions of a row of `knowledge.list` with
`deleted_only` (`decision_lineage.restorable_counts`: `decisions_retired`,
`decisions_restorable`, `decisions_restorable_until` and `decisions_restorable_ids`) and
the removal previews (`decision_lineage.removal_effects`) leave out a decision the caller
is not served: a row that carries a [removal entry](labels.md#reading-labelled-rows) the
caller does not hold counts as a key with no row (`decision_lineage._admitted_heads`), so
no read after the heads asks for it, and it counts in no outcome, as a decision with no
edge at the address does. The removal previews are those of `knowledge.inspect` with
`decisions_of`; of `knowledge.source.set_retention` (`would_delete`, in a dry run and in
its `CONFIRM_REQUIRED` and `preview_stale` refusals); of `knowledge.source.set_rules`
(`would_delete`, the same and in a write's answer); and of `knowledge.legal_hold.update`
and `knowledge.legal_hold.release` (`would_run`, the same). A restore does not restore
such a decision either, as `memory.restore` restores no row its caller is not served: it
stays retired and no `decision.cascade` row names it. The cascade's next pass revives it
(R3) only if an own edge was retired within the last 14 days when the pass runs, so a
restore in the window's last pass interval, or one made while `decision_cascade_enabled`
is off, can leave it retired; it is not deleted, and a writer of its namespace whose
label scope admits its row can restore it with `memory.restore` within 14 days of its
retirement. A label scope that cannot be built fails a count; in a restore it fails
before any decision is restored, and `knowledge.restore` answers no decision restored
with the degradation `decisions_deferred`, the document restored. The scope is built
only when an edge's key is in a namespace the caller reads, so whether that failure
shows depends on such an edge, whatever its row; the caller cannot cause the failure. A
document deleted in the derived shadow offers no decision, and its restore reads no edge
and restores none: none is mined from a document stored there, since mining refuses a
shadow's name and a label that names a namespace, so no edge cites the shadow, and the
edges at its address are the target's row's, which the restore leaves deleted.

The other documents that keep a decision live are read under the caller's label
condition too (`document_state.admitted_head_facts`): a document the caller's labels
hide reads as an address with no row. A withheld copy counts as stored and keeps its
decision live, as the cascade keeps it. A count therefore says what the removal does as
far as the documents the caller's labels admit tell: a decision that a document the
caller's labels hide keeps live counts as one the removal retires or deletes, while the
cascade keeps it. That happens only while the decision's row lacks a removal entry that
document carries, as after the document gained it since the decision was last mined
([mined decisions](labels.md#mined-decisions)): a decision carries the removal entries
of the documents it is mined from, so the caller's labels otherwise hide the decision
too.

The edges at a document's address are of decisions in any namespace and of any label,
and the heads read and the rows restored follow them, so with a caller each of these
calls holds the request's store figures back before its first read: `Server-Timing`
carries no `ch` or `pg` part. A worker and a call with auth off read the plain filter
and count every decision. The heads read and the read of the other documents take a row
before it is judged, so with no caller the org decides before each whether the request
holds its store figures back ([reading labelled rows](labels.md#reading-labelled-rows)):
a call in an org that holds no labelled row keeps them.

### Metrics

`loom.decision.cascade` counts decisions acted on by action, and under
`derived_deleted` the memories derived from them whose served row a provider's terms
purged: one for a memory whose rows under both names go on one pass, none for the
tombstone a move left, one each for a promoted row and the row it was promoted from
([terms causes](#terms-causes)). `loom.decision.cascade.lag_s` is the oldest of: a gone
document a served decision still answers for, a namespace left
with work, a namespace no pass reached since its last visit. `loom.decision.purge.lag_s`
is the longest wait of a decision removed for privacy, or of a version of one a
removal purges, for its purge. M1, the served
extractor decisions with an own `live` edge whose every own document is gone (a PR's
address reads live), is `decision_sources.orphans(org)` (namespace → count); it should
read 0 once a pass ran.
Under Postgres `loom.documents` lags the heads by the delivery time: read it twice a
pass apart before trusting a count above 0.

## Erasure

Quotes are document text, and `speaker` and `speaker_keys` are the label and person keys
of whoever said the outcome quote, so the erasure census counts the table, an edge holding
any of them:

- **Namespace** (`decision_sources.delete`): every edge of the namespace's decisions is
  deleted, then the edges of other namespaces' decisions that quote its documents are
  stamped. The census counts the namespace's edges and the other namespaces' edges that
  still hold text of its documents.
- **User** (`decision_sources.scrub`, before `documents.tombstone`): every edge quoting a
  document the user wrote is stamped with no uploader. The edges are found by
  `doc_user_id`, and through `loom.documents` (every version) while the documents exist,
  so an edge written before its uploader was known still counts.

A stamp rewrites the head as stored with no quote, flag, section, speaker or speaker keys
and `cause = 'erasure'`, keeping its state and `changed_at`, at a version at least 1 second above every
version its round read, then deletes the older versions. Keys are chosen from every version, not
the `FINAL` head, so a head stamped over older text-bearing versions (a step stopped
between its insert and its delete, or a stale rewrite that landed under the stamp) is
chosen again. A key chosen by three rounds in a row fails the step, and the saga runs it
again. No extractor write or backfill rewrites an edge stamped `erasure`. The steps change
no decision row: a decision in another namespace mined from an erased document stays, as
[extract decisions from a document](../features/tasks-and-decisions.md#extract-decisions-from-a-document)
says of `--into repo`.

`loom.decision_proposals` holds versions a source stated, with their quotes and each
quote's speaker: `decision_proposals.delete` deletes every version of the proposals of
the namespace's decisions and of those quoting its documents, and
`decision_proposals.delete_by_user` those quoting a document the user wrote, found as the
edges are. The speaker scope does not count the table: a speaker erasure judges each
proposal of a decision it finds, in any state, by the proposal's own quotes, deletes one
that quotes the person after emptying the quotes of the edges naming it, and deletes
every proposal of a key it purges
([decisions version by version](speaker-erasure.md#decisions-version-by-version)). A
privacy purge below a live revision does not reach the proposals quoting a purged
revision: a proposal stores no revision, so of the document purges only a whole one
deletes it. Storing the quoted `doc_revision` and adding the table to the purge's
floored tables (`_FLOORED` in `server/knowledge/store/document_purge.py`) would do that.

`loom erasure-re-verify --completed-since <time> --resume` repairs an erasure that a
build with no step for the table completed: it counts the edges the census would count
numbered before the saga's census and runs the same steps bounded to those versions. A
version is its writer's clock in nanoseconds, except a rewrite's, which is the version it
read plus one, so a rewrite made since the census of an edge first written before it
counts as before and is stamped or deleted, as the saga's own step would have done. Of an
edge whose head is numbered after the census, only the versions before the census are
deleted.

## Purge

A document removed for privacy (its retention ran out, its store deleted it, a rule or a
channel change excluded it, its author opted out, an erasure reached it) leaves every read
at once and loses every version and copy within 24 hours, under both storage authorities,
and under the ClickHouse authority leaves a `loom authority migrate` pre-copy too
([authority migration](authority-migration.md)). A document a legal hold covers is not
removed: its record is `deferred` and the document stays, restorable, until the hold's
release decides.

### Removal records

`loom.document_removals` holds one record per address and removal, filed under the name
its document is stored under: a namespace, or for a labelled document its derived shadow,
where the removal's tombstone, the purge and a Postgres head of the document are, so the
purge, a delivery's and a reconcile's check and the deleted list read it there. It holds
the address and the sha256 of it, the document's `doc_id`, the kind (`privacy` or
`restorable`), the cause, the state, the source's name, the item's type and time, the
numbers of the holds that deferred it, the change, rule and pass that wrote it, how the
removal was decided (below), and on a privacy record written `removed` the version of the
head its removal read (`removed_version`; 0 when it read none, and on every other
record). A record a hold's release marks `removed` over a deleted head holds that head's
version when the head carries the document the record names; with no head, or a head of
another document, it keeps what it held. No title and no text. After a restore, `loom reconcile` compares a
document head with that version
([restoring one store](../operations/backup-and-recovery.md#restoring-one-store)). A record
moves `candidate` to `removed` to `purged`, `candidate` to `cancelled`, and from an open
state or `removed` to `deferred` while a hold covers its document; `set_state` refuses
any other move before it writes, and writes only a record still stored in the state it
was read in, so a cancellation that read a candidate never undoes a removal written over
it since. `changed_at` is when the record entered its state: a retried removal keeps it.
One open record (`candidate` or `deferred`) exists per address and cause, and a removal
writes over it, or over its own `removed` record of the same document when it is retried.
Only a privacy record in state `removed` or `purged` makes a privacy removal
(`removals.privacy_removal`): a `deferred` one never does.

Every record names how its removal was decided (`removals.Decided`): the `mechanism`,
one of `listing` (absent from a complete listing), `lookup` (the item's own lookup
answered gone, or it now sits at another address), `feed` (a source worker reported it
gone), `scope_change` (it left what the source reads), `retention`, `rule`,
`privacy_exclusion` (the source's exclusion list), `opt_out`, `source_removed`,
`revocation` (the credential or the access was revoked or expired) or `erasure`; for a
`listing`, the listing's item count and `listing_digest`, the sha256 over its distinct
item ids, sorted, each followed by a newline, computed once per listing (a repository's
deferral, decided by its commit's file listing, records neither); and the reader
profile digest the source's registration pins (`profile_digest`, '' for a source with
none). The value is the server's, never a request's, and one that breaks these rules
raises before any record is written. A record written before records named a mechanism
reads `''`, and a rewrite of it takes its cause's (`MECHANISM_OF_CAUSE`). The
`knowledge.document.removed`, `.deferred` and `.purged` audit rows and a retirement's
`knowledge.delete` row, a hold's release included, carry the same keys, each only where
set: a listing that recorded neither its size nor its digest names neither.

A source's retirement of its own documents (cause `store_retired`, `source_retired` or
`copy_expired`) records each page it retires: restorable `candidate` records in one
insert before the deletes, then one insert that settles each `removed`, or `cancelled`
when the document is no longer the source's, a hold refuses it, or the page stops early
or fails. A crash between the two leaves candidates, which no reader takes for a removal
(`removals.restorable_removal` reads `removed` alone, and a removal request reads the
address's privacy records alone). A turn retires what its lookups confirmed gone once
they end, even when they spent the pass's time, since each lookup already counted in the
pass's document bound; a stop asked for ends it between pages, and a later turn looks the
rest up again. A crawl's retirements also stop between documents 20 seconds before its
authority's deadline, 30 seconds past the pass's budget, so the completed listing's guard
and the turn's closing checks still run; the turn reads cut. A repository's documents
leg retires without a record and
records only the retirements a hold keeps back. `knowledge.source.inspect`
answers a namespace admin the source's records of the last 30 days that removed, purged
or deferred a document, counted by mechanism and cause, and its newest listing decision:
its pass, the listing's size and digest, the profile digest and the documents it
retired. For a source whose copies live in a mirror, whose records name copies the
caller may not read, it answers nobody, and for any other source only an admin whose
labels hide no document of the namespace
([labels](labels.md#counts-over-every-document)).

`document_removals.privacy_remove` writes the records first, then a tombstone for each
live document through the document funnel (`knowledge.bulk_delete`'s path, review route
`internal:privacy-removal`, which no review policy refuses), so a removal that stops
between the two leaves a record the purge finds. The delete is handed the version the
removal read of each address, the one its record holds (`removed_version`), and
tombstones an address only at that version, under either authority: when the delete finds
an address at another version under the sources' claims, written or deleted after the
removal read it, it deletes and records nothing of its page and the removal answers the
409 of a moved head (`HeadMoved`). The records written stay `removed`, each naming the
document its removal read: at an address whose head is another document by then, the
purge deletes only the versions below that head's revision (below); the removal's caller
asks again and decides on what the address holds then. The purge's repair hands its
delete the version it read in the same way. Under the Postgres authority the removal
first asks, in the read a list delete uses, whether an address of the call (one it was
given, or the summary's address of a recording's transcript it was given) has a head
above the row it read of it, or a head and no row. With one, the whole call is refused
with 409 (`HeadUnpublished`, or `HeadMoved` for a head a write committed since that read)
before it writes a record, a tombstone or an audit row ([storage
authority](storage-authority.md#knowledge-documents)). It writes one
`knowledge.document.removed` or `knowledge.document.deferred` audit row per document,
naming it by `address_hmac`, a hash of its address keyed by the root secret, never by
title, address or upstream id ([audit rows and pass
ids](source-governance.md#audit-rows-and-pass-ids)).

Finished records (`purged`, `cancelled`, a `restorable` record in `removed`, and a
`restorable` `candidate`, which only a retirement that stopped between its two inserts
leaves) are deleted by key, every version, 120 days after `changed_at`, past the 89-day
restore window.
A knowledge delivery a publication parked for a `purged` record stays parked after the
record is deleted, by its own `last_error`
([parked deliveries](../operations/postgres.md#what-the-boot-checks)).
The table has no TTL: a TTL merge could leave an older version of a key
the `FINAL` winner, and a resurfaced privacy `removed` record would purge a document
written again at the address.

### The document purge

The `knowledge_document_purge` worker walks the privacy records in state `removed` in key
order and purges up to 16 batches a pass, each of at most 1,000 addresses of one namespace,
then reads the residue and writes `purged` for each address that reads clean. It starts no
batch past 80% of its 900-second deadline and stops while a mutation of a table it purges is
unfinished; a pass cut by the batch bound, a full page or the deadline runs again after
`knowledge_document_purge_behind_interval_seconds`. A batch that raises (a bucket that
refuses a delete, a store error) is noted on the pass and counted `left`: its records stay
`removed`, and the walk moves past it to the batches of the orgs after it, so a cut pass
still runs again after the behind interval, while a walk that ends with a failed batch waits
the 600-second interval before it reads those records again. After its batches it deletes
the finished records, selecting them at most every 6 hours; a failed selection or delete of
finished records runs again at the next pass, after the interval.

`document_purge.purge_documents` reads, before any delete, every version of each address:
the revision of the live head when one is left, every `doc_id` the address held, and each
table's floor. A whole purge (no live head) takes every version that read saw: its floor
is one past the highest revision it read, and its version floors one past the highest
versions, so a version written while the purge runs numbers above them and stays. A live
head whose `doc_id` is one the record removed is never treated as written again: the
address is answered in `unremoved`, the worker tombstones it again (`tombstone_again`)
and purges it whole at the same pass. A live head of another `doc_id` is a document
written again, and only the versions below its revision go. Then, per slice of addresses
that fits one form field:

1. Under the Postgres authority, the document's heads, deliveries, jobs and datasets, in
   one transaction that keeps each `doc_id` as evidence (`loom.erased_documents`), so a
   commit from a removed document answers `DocumentErased` and nothing republishes what
   follows. A head that transaction locks and the floors did not account for (live, or
   written since the read) keeps its revision and what is newer
   (`pg_documents.locked_floors`), and the transaction answers its address as written
   since. On a whole purge a job created before the removal goes, open or finished, and
   a run of a deleted job stops at its next read or save of it, or at the read that
   follows a lease renewal that found no row, and deletes the chunk version it saved as
   its own clock stamp and sent no document row for (a version numbered one past the row
   the run read is left as it is stored); the per-item labels' references to the address
   go too, each item set that held one retired in the same statement (step 6).
2. The chunks, then the coded copies of their vectors and their postings, of each version
   below its floor that `loom.chunks`, `loom.chunk_ivf` or `loom.chunk_supersessions`
   holds a row of, so a pass names a version while any of the three does.
3. The chunk supersessions: removed before the chunks, they would make those chunks live.
4. A request that the document index drop its copies at its next rebuild (below).
5. Parses (section paths hold transcript words), discussion turns, held values, anchors,
   dataset rows and datasets. Below a floor that keeps the document, a held value's row
   that a person released or purged is first stored again at the floor, without its sealed
   value, preview or placeholder positions: the decision outlives the versions it was made
   on, and none of their text stays.
6. On a whole purge only, the tables without a revision column: ingestions, marks, links,
   drafts, the decision proposals that quote the document, whichever namespace holds
   their decision, and the per-item labels' references to it (`loom.label_item_sets`, by
   its mirror). Each item set that held the document is first retired by a waited insert
   of its retired row, and only those sets lose the item, so an item set first stored
   since the read keeps it until the next pass. A retired set reads for nobody, even once
   a document is written at the address again and a write cites it: that write stores its
   items under another id ([labels](labels.md#per-item-entries)).
   None of an address written since the read: one the Postgres transaction
   answered, or one with a `loom.documents` row step 0 did not see (checked just before,
   with sequential consistency). Of the ingestion jobs and drafts, which a new write at
   the address reaches before any `loom.documents` row (a re-upload, a draft of a new
   document), only those created before the address's removal: the worker passes each
   address's newest removal time.
7. The originals in the document bucket that no remaining version names, nor an open
   upload or an open ingestion job needs
   ([older versions and originals](legal-holds.md#older-versions-and-originals)), and no
   stored version of a document under an active legal hold names.
8. `loom.documents` last, so a retry before it still finds every key.

An address the read found no head and no row of (an earlier pass deleted them and left a
mark or a row a run in flight wrote after its step) keeps the whole floor: a write over
no head numbers revision 1, like the rows a purge may have left, so no revision tells
them apart. When the Postgres transaction finds it written, every floor of it drops to 0
and no later step names it. Otherwise its `loom.documents` delete is skipped when the
check before step 6 finds it written since, and a write that lands after the
transaction, or under the ClickHouse authority after the read, can lose its chunks and
parses until it is written again.

Under the ClickHouse authority, a `loom authority migrate` pre-copy holds the documents'
heads and dataset catalog too: after its deletes, a purge that named an address takes its
namespace out of the pre-copy (`authority_copy.forget`), a purge that then raised too, to be
copied again, purged, by the next pass ([authority migration](authority-migration.md) says
when). A purge that cannot reach the pre-copy raises, and its batch is left.

Each delete names literal keys or a floor read before the first delete, so a repeat is a
no-op. `document_purge.residue_by_uri` counts what is left by the same floors in ClickHouse,
Postgres and a pre-copy; a record stays `removed`, counted `left`, until its residue reads
clean. `tests/unit/test_document_purge_coverage.py` fails when a table with a `source_uri`
column is in neither `PURGED_TABLES` nor `NOT_DOCUMENT_CONTENT`.

### Vector copies

An HNSW index holds a copy of each vector until it is built again. An automatic purge
joins the namespace's purge window (`index_state.request_purge_within`): the first
request writes a `purge_due` row whose window closes 12 hours later, or at the caller's
`due_by` when that is sooner, and later requests write nothing while that window closes
in time. The write itself keeps a pending window's close while it is still to come, so
two writers that read the state at once never push the rebuild later, and a writer that
cannot read the state writes a `purge` row, which the next audit answers. The first
audit after the window closes rebuilds the index once for every purge of the window, and
the rebuild drops the partition holding the copies. The worker passes `due_by` as its
batch's oldest removal plus 22 hours, the 24 hours less an audit period and a rebuild. A
caller that asks for its copies to go now writes a `purge` row, which the next audit
answers.

### The decision purge

`decision_purge.purge_decisions` removes extractor decisions with every version, under
every `memory_id` the key ever held, and every derived copy (`DECISION_PURGE_TABLES`). Per
namespace, in groups of at most 500 keys:

1. Every id the key ever held is read from its history and its head, before any delete and
   on every call, and every record id from the record history; under Postgres also the
   record ids of the extractor's decision heads in `records` and of its rows in the
   namespace's pending `record.publish` jobs, since a record whose send is pending is in
   no ClickHouse table yet. Then the names only the group's rows hold leave the entity
   alias map (below).
2. Inside the rule-256 fence a forget takes (the namespace's gate and every stripe), the
   heads are read again and each one's label is recorded on the key's edges that are not
   `deleted` (`decision_sources.record_purged_labels`). The head is the key's newest row
   under the namespace's name, or, where that name holds none, under the key's other name,
   since the retention window may remove a move's tombstone while the row the move stored
   stays. A move's tombstone under the other name, which a move back into the namespace
   leaves, stands for no head: it carries no label of the decision. An edge of the head's
   id takes the name that holds the head and the head's removal entries, or, where the
   head is the plain tombstone a move left, the key's other name with no entry, since the
   decision lives on under that name. An earlier incarnation's edge takes no label. Each
   edge records the label it held joined with the one it takes (`lineage.joined_label`,
   below), so no record loosens a known label: a later purge call of the key finds the
   rows an earlier call's deletes took gone, and may read a later incarnation, whose id
   takes no label on the earlier one's edges. A label that names neither of the key's two
   names, which a decision move's copy carried from the namespace it left, is replaced,
   not joined. A decision whose label loosened after a call recorded it (a removal entry
   dropped, a move back into the namespace) keeps the label that admits fewer readers. The
   cascade's purge and a rederive's take no per-key lock, but their fences over one key
   exclude each other, and each of the record's writes is marked uncertain while it runs,
   like the deletes: a write cut on the client, which the server may still commit, leaves
   the fence held to its time to live, as a cut delete does, so two calls' records never
   overlap. A failed read of the record (of the heads, the labels or the read back) leaves
   no write in flight, and the fence is released. An edge is written at its version read
   plus one, so a later call over the same heads writes nothing. The edges are read back,
   and one a rewrite took between the read and the write is written again at its new
   version, in at most three writes in all; an edge still to write after them stops the
   group before any delete, for its caller's next call. An erasure's purge records none
   unless it keeps a key's row under the other name, since its confirm deletes every edge
   of its other keys, nor does a decision move's, whose `deleted` edges no count takes.
   The fence holds every write of the namespace back until the deletes; then the Postgres
   authority's heads, revisions, deliveries, unconfirmed markers, followers, usage
   counters and content keys of every id, in one transaction with the commit's lock order
   (heads, generations, deliveries) that marks the org owed a content key retirement last
   ([content keys](storage-authority.md#content-keys)), each id kept as evidence, and the
   wait for the removed deliveries' leases (a delivery's send holds no stripe); then, in a
   second transaction under each key's record lock, the extractor's decision heads of the
   keys (their `record_fields` with them) and every record id's rows in the record jobs,
   and the wait for those jobs' sends; then, under Postgres, the namespace's content
   delivery rows are read and waited for, within half the fence's time left (a content
   send holds no stripe either, and one admitted under a key's head lock before the
   purge's opened its row before that commit); then the embeddings and the memory index's
   purge request, the records, the conflict rows of the keys that name one of them as the
   prior or the incoming one, by the record ids read in step 1, then the record history,
   the conflicts naming one of the memory ids, chunks, statistics, the entity rows, the
   graph rows no other key links, the key links, entity vectors, by-id references, cached
   answers and precedents, the history and the heads last. 3. Outside the fence: the
   consolidated summaries that cited a key are downgraded, a `memory.tombstoned` webhook
   for each live head, then the residue check, bound a part of the group at a time as the
   deletes are, so its keys and ids fit one form field. Under Postgres it also reads the
   keys' memory and record heads in the authority: a delivery's send holds no stripe, so a
   key committed again during the deletes, or under an id step 1 missed, can land between
   them, and its head keeps the key unconfirmed. A record head the second transaction
   deleted names its record id to the ClickHouse deletes, though step 1 did not read it. A
   content delivery row still there after step 2's wait keeps the whole group unconfirmed,
   with no residue check: the next call deletes by key what that send landed, then
   confirms.

A decision a labelled write stored in the namespace's derived shadow keeps its identity,
key and id there, and the write left a plain tombstone under the namespace's name
(`labels.SUPERSEDED_TRACE`), where the decision's edges stay. So a key whose rows under
the namespace's name read clean then takes the same steps under its other name
(`decision_purge._purge_other_name`), where the residue check there finds a row of the
key's identity in `loom.memory` or its history, or under Postgres a memory or record head;
a key with nothing there takes no fence and sends no delete there. Those steps record no
label: where the purge records one, the fence under the namespace's name recorded it
before any delete, from the tombstone there or, where the namespace held no head, from the
row under the other name, so the label is read while the rows it comes from stand. The
key's edges are written `deleted` only once neither name holds a row of it, but a served
row under the other name a person or a process stands behind that the purge keeps
(`purge_keys`' `kept_there`: the cascade's and the expiry's delete under such a row, and a
decision move's), so a purge confirmed leaves no copy of the decision's text in the shadow
but the words a person stands behind; the lineage worker purges the rows a purge of the
namespace's name alone left there ([residue in the derived
shadow](#residue-in-the-derived-shadow)). A decision move's purge of its source takes both
names too, though the move copies the rows under the namespace's name only: a row left in
the source's shadow would keep the decision's text where no later erasure of the decision,
which works on its key in the target, reaches it. It reads each key's newest row under the
other name first and keeps there only a served row a person or a process stands behind,
judged as the cascade judges the row beside a head (a pin, an attestation, a person's
edit, a recorded outcome or a restore, or an author not read, which the frozen rule never
guesses), so the key is confirmed with that row left served, as the cascade's delete
leaves one; the history under a move back's tombstone, another hand's tombstone, a row in
a status no verdict judges and a served row no one stands behind go
(`decision_moves._apart`). Why each kept row stays is written to `kept_by` of the key's
`deleted` edges (`purge_keys`' `kept_there`), as the cascade's delete writes it: a restore
the row's own `kept` edge records, whatever reason comes first, else the reason the row
shows, or `author_unread` for a row whose author was not read. A later call that judges
the row once that `kept` edge is gone, as after a confirm that stopped partway, reads the
restore from a `deleted` edge; the confirm writes a restore's `kept` edges last, once
every other edge of the key is written (`decision_purge._confirm`). Before the purge takes
the namespace's name under a row it keeps, that row's history there loses the texts a
delete of the whole decision takes, its own text kept in either stage form, as before the
cascade's delete under a row kept beside (`decision_purge.redact_kept_history`, over
`decision_purge.whole_texts`), so the decision's words leave the source with the move.
Unlike `memory.redact`, that redaction leaves the key's change requests: the purge carries
each one the target lacks and then deletes them under its own check, and the purge of a
decision a narrowing copied into other keys carries none and deletes them with its rows.
The purge a later call finishes reads those texts from the copy at the target, which holds
every record and memory version the move copied, since the source's are gone: a row a
person pinned, edited or restored after the first call judged it one to take is kept then.
A copy whose history there does not yet hold its head version (under the Postgres
authority, one its publication has not brought to ClickHouse), or a read that finds no
text at all, deletes nothing there and leaves the key unconfirmed. While a version is
left, or a key's read or redaction fails, nothing of that key is deleted and it stays
unconfirmed for a later call, while the other keys of the purge go on; a version refused
as the row's live head ends the wait, logged. The redaction runs before the purge and
outside its fence, so a head written at the source after it (a pin, or an outcome, which
take no review lease) undoes the copy and leaves the redaction standing; the texts it took
stay in the decision's own records and versions under the source's name, which the next
move redacts again. The steps under the other name run only while the row there stands at
the version read, checked before the prune and again inside the fence there (`purge_keys`'
`held_there`). A move reads that row under the decision's review lease, which a pin does
not take, and the purge a later call finishes once the source's rows are gone
(`decision_moves._finish_gone`) holds no lease: every reason to keep the row writes a
version, so the check inside the fence, which holds the key's writes back, is what guards
the read. A row written there since keeps the key's rows there and leaves it unconfirmed
with its edges standing, so the cascade still reaches the row, and the next call judges it
again. The lineage worker's residue pass judges a key a move wrote `deleted` when a mark
names it, keeping a restored row while served and judging any other from the row at each
turn ([residue in the derived shadow](#residue-in-the-derived-shadow)). A move by an
earlier build wrote no mark, and neither does a move's write where the key's address-less
edge holds a deletion the counts take, an earlier decision's purge for good at the key,
which stays (`decision_sources.set_edge_state`): the rows such a move left in the source's
shadow stay where they are. The removal of a move's copy and the purge of the proven-query
records a user erasure finds take the namespace's name alone: a move writes its copy under
the target's name only, and the erasure's census finds each record under the name that
holds it. The purge of what a privacy removal's version plan takes under the other name
(`decision_purge.purge_other_name`: the row beside the head, or the history the cascade's
own purge left there) takes that name alone, with no lineage: the key's rows, records,
edges and links under the namespace's name stay the decision's. Before its steps there it
deletes the org's cached answers and precedents that cite a key with rows there, as a
redaction does (`decision_purge._drop_cited`): an ask of the namespace was served the row
there and may quote it. Where that name holds a row no verdict judged, or a served row
stating a text the plan keeps, the plan redacts there only the memory versions that state
a text it purges, strips or scrubs (`decision_purge.redact_other_name`). A speaker
erasure's census of the decisions it purged counts their rows and heads under both names.

A transfer job whose payload carries one of the ids loses it in the same Postgres
transaction, every pair in one statement (`jobs.scrub_memories`). The keys' proposals go
with the by-id references, every version. A conflict row holds both records' values of its
field, so one that pairs a purged record with another writer's record goes with the purged
one, and one between two other writers' records at the key stays. The records go before
their conflict rows: once `loom.memory_records` holds no row of a purged record, a later
record write at the key finds no prior of it to pair with, so such a write does not undo
the conflict delete that follows. The record history goes after both: the purge reads its
record ids from it, so a call repeated after a failed statement reads the same ids. For
the same reason the purge does not reach a conflict row naming a record the history no
longer holds. The `orphan_vector_reconcile` worker deletes it: each pass reads the
conflict rows older than `orphan_vector_reconcile_grace_seconds` that name a record
neither `loom.memory_records` nor `loom.memory_record_versions` holds at the row's org,
namespace, schema and key, up to `orphan_vector_reconcile_max_keys_per_pass` keys, the
orgs in turn, and deletes each key's rows naming such a record with the purge's statement
(`record_conflicts.delete_naming`). It reads no row of an org that takes no work, nor of
an org an absorb that has not landed brings, whose conflict rows the absorb copies in
before its record rows. Such a row is gone within one
`orphan_vector_reconcile_interval_seconds` of the later of its record's removal and its
detection plus the grace, or later while its org is left out or more keys hold such rows
than a pass takes.

A decision's entities put its names in the alias map (`entity_canonical_map`), its
blocking keys (`entity_name_keys`) and `entity_degree`. Before its fence, a group reads
the names its rows hold (their entities, every version, and the names of their link and
type rows) and prunes those no other row holds and no person decision names, by the
statements of a user erasure's `entity_names.prune` (`steps_memory.prune_names`): a
mention mapped onto one is mapped as itself, then every map row, blocking key, degree row
and one-time pass entry naming one is deleted and counted again. A row left raises before
any of the group's rows go, so the next call reads the names again. Neither a row of an
id the group read nor a link or type row whose memory row `loom.memory` no longer holds,
whatever its writer, holds a name: such a link row waits for the mutation of a delete,
of an earlier group, call or writer. Under Postgres a link row whose id has a live head
still holds, since a row whose publication is pending is in no ClickHouse table yet.

Inside the fence, before the deletes, the group reads its names again, since a write that
landed after the prune (a re-record, an outcome, the entity extractor's tags) may have
added one; the fence holds back any later write. Once the deletes ran, the group prunes
the names of both reads again. Two purges of different keys in one namespace whose rows
held a name together each keep it in their first prune, as the other's rows still hold
it; the later of their second prunes finds neither set holding it and removes it. Each
prune first waits for the namespace's graph projections in flight, which write their
names after their row, and both run outside the fence, whose deadline has no room for
the mutations they await. A second prune that raises leaves the group's keys unconfirmed;
its rows are gone by then, so the next call prunes only the names their history and
link rows, while their mutations run, still give it.

`memory_versions`, `entity_edge_rows` and `entity_triple_rows` carry projections, so their
deletes are `ALTER TABLE ... DELETE` mutations that nothing waits for, sent by a group
inside its fence after the heads (`store.send_mutations`): the entity rows by the ids a
table still holds, the history by identity and key, one statement a table binding what one
form field holds, the rest left to a later call. The history names every id until its
mutation finishes, so a row's is sent only once no entity table holds a row of its ids, and
no table takes one while one of its own runs. An edge is written `deleted` only for a key
whose rows all read clean. Its address-less row at a document namespace keeps one label
whatever the versions of the key's edges (`set_edge_state`'s `recorded_label`): the labels
those edges record, joined into the one that admits a reader only where each of them does
(`lineage.joined_label`). A label that names another namespace stands for them all, and
otherwise the namespace's name carries every removal entry of them, so an edge a rewrite
left with an earlier label of the decision, or with none, admits no reader the last label
does not. The row records none where only an earlier incarnation's edge cites that
document namespace. Another writer's `deleted` row records none. A key with rows left is
answered unconfirmed and its caller calls again. No edge waits for the org's content key
retirement, after which no copy of the keys' content keys can be unwrapped. The purge
records no content refusal: a purged decision is not refused.
`decision_purge.mutations_behind` tells a caller to defer while a table holds two
unfinished mutations.

`decision_purge.purge_derived` removes the rows derived from a decision a provider's
terms delete ([terms causes](#terms-causes)) by the same steps, one identity's keys a
group, over `DERIVED_PURGE_TABLES`. What each statement binds decides whose rows it
reaches:

- the group's agent, user and session and its keys, or the ids read for them: the heads,
  history, embeddings, records (of any schema; under Postgres the identity's record
  heads), conflicts, document statistics, entity rows, by-id references, proposals and
  corrections, which leave a key where a row the call keeps has the same identity under
  the other name;
- agent, user and key: a long value's chunks (with the session of its `memory.set`,
  `memory.set:<key>`, so a conversation's chunk naming the key as its parent stays), the
  reinforcement rows and the entity vectors; agent, session and key: a transcript chunk's
  links and a procedure's runs (a run names the agent and session that reported it).
  Each serves every row of those columns at the key, so it leaves a key where a row the
  call keeps has them;
- the key alone, for a promoted row (identity `_shared`, `-`, `-`): `loom.shared` and its
  history, and under Postgres the authority's shared head by its own id;
- the key alone where no writer is named: the key links and graph rows for the keys no
  other identity holds live, and the cached answers and precedents citing a key (for a
  derived row, in the step below). Once per derived purge (`purge_derived_of`), before its
  per-name calls, for the rows of both names (`decision_purge.purge_key_derived`): the
  cached answers and precedents citing a key of a purged row, under the namespace's name,
  where an ask stores them; the learning candidates of a key taken whole (no row the pass
  keeps is there, under either name), with every procedure run there, as a procedure's own
  delete takes its key's ledger; and every version of a suggestion of a purged row whose
  identity no kept row has, or naming a key taken whole at either end or as the target,
  with that suggestion's rejections, by fingerprint.

A call under the derived shadow's name binds that name for the rows and their copies,
beside the rows kept there: a long value's chunks, the document statistics, the
reinforcement and folded rows, and a labelled capture's transcript chunk links are stored
under the name that holds the row, and a labelled row projects no entity rows. It binds
the namespace's name for the procedure runs and corrections, and the key step binds it for
the cached answers and precedents, the learning candidates and the suggestions: a write or
an ask records those there whichever name holds its row, so a row kept under either name
keeps what it shares.

Its groups send no mutation. Once they ran, the call sends the mutations of the rows they
left in one fence over them, one statement a table for the rows of every writer: a table
takes no mutation while one runs, so a mutation each group sent would keep every later
group's rows waiting a pass. A statement binds what one form field holds, and a list longer
than that leaves the rest to a later call, which finds it still held. Its residue check
alone confirms a row, and it answers both the rows whose deletes ran, which the cascade
audits, and those confirmed. It writes no lineage edge. Its reads run as the extractor's do,
and so do the cascade's reads of the edges and marks that decide which rows it is given:
sequential, with the condition cache off. `DERIVED_NOT_PURGED` names the tables it leaves
and why.

### The orphaned purge

A per-item decision whose governing item resolves to none (its record's `scope` set and
`origin_item` empty, [per-item decisions](#per-item-decisions)) with a standing head is
orphaned: no list admits anyone to it. `decision_orphans` counts a collection's orphaned
decisions in its one live mirror (`server/memory/store/decision_orphans.py`), reading the
mirror's decisions and their governing items and never an edge's `source_uri`, so no
source is read from a collection admin's call. The worklist's `decision_orphaned` kind
answers one entry for the collection with the count, a floor past 10,000. A read of the
kind that lists no entry (a count-only read, the dashboard's badge) asks only whether any
decision is orphaned, with no sort and no count, and never runs the capped count.

`decision.purge_orphaned` (admin on the collection, audited, not served over MCP) refuses
every call with reason `cascade_off`, the dry run first and before any read, while no
decision cascade runs to finish the purge: `decision_cascade_enabled` off, or, where
nothing runs outside the process (Loom Lite), the process running no `decision_cascade`
worker. A call without `preview_sha256` answers the count of the first 10,000 by memory id,
`capped` past them, and the SHA-256 of their sorted ids. A call with the hash reads the set
again and refuses one that changed with reason `preview_changed`, so a decision that became
readable since the dry run is never deleted, and just before it marks them it reads the
set's keys again under the same predicate, unfiltered by the caller's labels and bound a
slice at a time so that no slice outgrows one form field, leaving out a key it no longer
holds (one a presenter listed since the set was read, or one written again, deleted or
marked since), since the cascade deletes a marked key whatever its head.
The call runs no purge itself:
`purge_decisions` deletes a key's heads on its first call and confirms it only once its
residue check finds nothing, so most keys need a later call. It reads the set's edges
(every incarnation's) and writes each one that is not `deleted` and carries no privacy
cause as `retired` with cause `orphaned`, its quotes, speaker and check flags emptied at
once, then touches the mirror's memory write mark, so the cascade sweeps the mirror at its
next pass. An edge with a privacy cause keeps it, as the cascade's own phase 1 leaves it,
so the delete runs under that cause. A decision every edge of which carries one takes the
mark on its first `kept` edge, whose cause a keep copied from its document's removal,
which the cascade reads again; with no kept edge, each edge is a privacy mark the cascade
already selects. It reads the edges again and answers in `queued` the keys with a marked
edge: a key none of whose edges it could write (each rewritten since its read), or with
no edge to take the mark, stays orphaned for the next call.

The cascade selects a marked key on every pass ([candidates](#candidates)) and decides it
`delete` by R0o, never by the per-version plan, under the privacy cause behind the key (an
edge's, an own `kept` one's included, or a gone document's), else `orphaned`: a provider's
terms purge what was derived from it first, an erasure deletes its edges unless it keeps
the row in the shadow a person or a process stands behind, and the audit row and `due_by`
name that removal. Phase 1 tombstones a standing head with the privacy trace of that
cause, so R3 never revives it, and leaves the mark on the edges that carry it; the pass
defers while `decision_purge.mutations_behind()`; else `purge_decisions` runs with that
cause, and a key it leaves unconfirmed keeps its marked edges and is purged again on a
later pass until its edges read `deleted`. Each confirmed key is audited `deleted` as
every cascade purge is. The mark sits on `retired` edges and the edge drop deletes only
`live` ones, so no build's drop removes it.

### Residue in the derived shadow

A purge that took a decision's rows under the namespace's name alone deleted them there,
wrote the key's edges `deleted` and left the rows a labelled write stored in the
namespace's derived shadow: the decision's text, its history and its copies, served to
the shadow's readers. A build N-1 replica's purge does that, and so did every purge before
the purge took both names ([rolling upgrades](rolling-upgrades.md), rule 1448). No
candidate arm selects a key whose edges all read `deleted`, so the cascade never judges it
again, and a speaker erasure, which finds a decision through the edges that serve it,
never finds it either.

The lineage worker reads each namespace's shadow for such rows (`decision_residue`) at a
process's first turn of the namespace, at each turn while the last one cut its page or
left a key, and every six hours, while `decision_cascade_enabled` is on; a shadow's own
name is read at its target's turn. A page is 2,000 of the extractor's keys from the turn's
cursor, in key order, read by their history under the shadow
(`decision_sources.shadow_keys`), aggregated in key order in blocks of 1,024 rows so that
the read stops a few blocks into each part, wherever the cursor stands and however large
the shadow is, then the page's edges under the namespace, read by its keys
(`decision_sources.shadow_edges`). Over the same keys the page reads, at most 2,000 of
them, the keys an erasure's keep marked (`decision_sources.erasure_marks`, below), and it
ends where the first of its two reads that filled its bound ends. A key is residue when
every edge of it reads `deleted`, one of them names the memory id of the key's newest
version in the shadow, and that version is more than an hour old (the extractor writes a
row, then its edges). The purges of this build leave a key's row in the shadow on purpose
only where a person or a process stands behind it: the cascade's and the expiry's delete
([deciding](#deciding)), under an erasure cause too, and a decision move's purge of its
source ([the decision purge](#the-decision-purge)). Each such purge writes why the row
stays to `kept_by` of its `deleted` edges: a restore the row's own `kept` edge records,
whatever reason comes first, which the row itself cannot show, else the reason the row
shows, or, for a move's keep of a row whose author was not read, `author_unread`. The pass
keeps the served row of a key whose restore is marked, with no author read, and takes a
tombstone, a rejected row or the history a purge left, as the cascade takes a restored row
the person deleted or rejected; any other kept row is judged from the row, as every
residue row is, so it stays while pinned, attested, edited or with an outcome recorded,
and goes at the turn after that ends. Of the keys a decision move wrote `deleted`
(`moved`), the pass judges only those a mark names, which only a move of this build
writes: a move of an earlier build took the source's name alone, judged nothing in its
shadow and deleted the `kept` edge that recorded a restore, so a row a person restored
there reads as one no one stands behind. The rows such a move left stay where they are. A
key with an edge that is not `deleted` is the cascade's, which judges its row in the
shadow ([the decision purge](#the-decision-purge)).

A cut page marks the pass behind, as the cascade's does, so the next page is read at the
next pass, `decision_cascade_behind_interval_seconds` later: a shadow of n extractor keys
is read in n / 2,000 passes, rounded up, one page each, and read again from its first key
six hours after its last page. A key left on a cut page (a purge not confirmed) waits for
the next reading, and a key left on the last page marks the turn behind and the next one
reads that page again; a key held (below) marks nothing, and the next walk reads it again.
The cursor lives in the process's memory, so a restart reads the shadow again from its
first key.

Each residue key is judged as the cascade judges a decision's row in the shadow, over the
head read at the version the page read: a head at another version (a write since the page's
read, or under the Postgres authority a version not yet in ClickHouse's history, such as
one whose delivery is parked) holds the key for the next walk. The turn counts the keys it
holds (`residue_waiting`, not public) and logs one line with the namespace and the number
it holds for each cause: a head or a history at another version than the page read, a row
written within the settle window and a refused wait (both below). The walk moves on.
Where that head is a move's tombstone
(`labels.left_by_a_move`: a keyed write, a copy, a restore or a declassify stored the
memory under the namespace's name, with its id), the pass reads the keys' rows under the
namespace's name, one statement a page. Where a key's newest row there holds the
tombstone's memory id, the pass judges that row in place of the tombstone, by the rules
below: one that is not tombstoned lives on under that name, where no edge that stands
serves it, and a row the cascade kept beside its purge that a move stored there goes once
its pin is removed, as it would have in the shadow (for a key an erasure's record finds,
while that record lasts, below); a tombstoned one is not served and goes. The author of
such a row's content is read from the shadow first, where its versions before the move
are: the move's own version under the namespace's name names the last writer before the
move, a pinner or a copier, and is read only for a text first written there. A key whose
name holds no such row was purged there after the move (a purge that took the namespace's
name alone), and its tombstone is judged as one a delete left. A served row a person or a
process stands behind (`decision_lineage.frozen_by`: pinned, attested, edited, an outcome
recorded), or one whose purge marked a restore, stays, unless the cause its edges recorded
is a provider's terms or the orphaned purge; under a privacy cause its history loses the
memory versions that state a text the extractor wrote under either name
(`EXTRACTOR_ACTORS`), its own text kept as decided and as proposed
(`decision_cascade_acts.settle_in_shadow`): in the shadow, since the purge of the
namespace's name took the whole decision, its versions there included, and for a row
living on under the namespace's name, there too, where the move carried the extractor's
text. That purge took the decision's records too, so the two forms come from the row's
text alone (`decision_purge.own_forms`, `decision_statement.stage_forms`). A served row
whose author is not read waits for a later read: the frozen rule is never guessed. Under a
provider's terms the rows derived from the decision go first (`purge_derived_of`, over its
row in the shadow, audited as [terms causes](#terms-causes) describes but naming no
document, `settle_in_shadow`), and a key whose derived rows are not all confirmed gone
waits for a later turn. Every other row, a tombstone a delete left, a row in a status the
cascade does not judge or the history a purge left, is purged there with every version and
copy (`decision_purge.purge_other_name`: the org's cached answers and precedents that cite
the key first, the vectors at the next audit), and a row living on under the namespace's
name with the whole decision under both names (`decision_purge.purge_keys` with its cause,
`both_names`), in groups of at most 500 keys, a purge of both names taking one cause, over
the version of the row the turn judged (`held_at`): a key written since is left out of its
group, which runs again without it, and is judged again at the next turn. Nothing is sent
while `decision_purge.mutations_behind()`, and a stop of the pass is honoured before each
group. Every other purge of this build that writes `deleted` edges takes both names, so no
residue key calls for a retire, and nothing is written to the edges but where an erasure is
among the causes they recorded (`Residue.erased`): once the key's rows are gone from both
names, the pass deletes its lineage links under the review lease of the row the turn judged
(`decision_lineage_links.erase_purged`; a purge under the shadow's name deletes none), then
the `deleted` edges it reads, each at the version read (`decision_purge.erase_edges`, whose
read of the edges and read-back are decision reads at sequential consistency), as an
erasure that took both names leaves neither; for a row living on, the purge of both names
under an erasure cause deletes the links and every edge itself. An edge that is not
`deleted`, or a version written since the read, is another incarnation's and stays. Where
the delete of the links or of the edges fails once the rows are gone, the edges stay
`deleted` with the erasure's mark, and a later turn finds them: each page reads the keys of
its range every edge of which reads `deleted`, one written by an erasure's purge with a
mark, each with the memory id of its newest marked edge, in one statement whose inner read
takes the marked edges' keys from the state, cause and mark columns and whose outer read
merges only those keys' rows (`decision_sources.erasure_marks`). Of those with no version
in the shadow, the pass reads the rows under both names, tombstones included, at sequential
consistency (two statements a page), since the history does not tell: a row can stand in
the shadow with no history, where the [memory retention
window](../features/memory/retention-and-erasure.md#configured-retention) removed its
versions while its own expiry keeps the head, or on a replica that trails. A key whose row
stands under either name keeps its edges, and its page's next reading finds it again; every
other key loses its lineage links, under the lease of the row the mark names, and then its
`deleted` edges (in groups of at most 500 keys). Under any other cause, the lineage links
sent since the keep (the decision's own and other decisions' links to it) stay where the
row goes in the shadow, or where the purge of both names fails to delete them once both
names are clean: no turn reads such a key again, and the links name the decision's address
alone, no document and no text, so no read resolves them. The row's deletion was audited
when the row went, and that subject stays true whatever becomes of the edges. After each
group, whether or not its purge returned, each key whose row the turn judged and no longer
finds under the name that held it, or for a row living on under either name, is audited
`deleted` (`decision.cascade`, `reason: source_removed:<cause>`, a provider's terms first
among the causes its edges recorded), carrying the label of the row as the turn read it, so
only a reader of the row is served the subject, and counted in the pass's `deleted`; the
subject names no document, since a `deleted` edge keeps no address. A head the purge left
is neither audited nor counted, and a key whose history alone is left takes no subject: its
head was audited when it went. Each redaction of a kept row's history deletes the key's
change requests under both names and the org's cached answers and precedents that list the
key, and sends the `memory.redacted` webhook (`curation.redact_version`), as the live
cascade's redactions of a kept row do: a request can quote a text it removes.

A purge under an erasure cause, the speaker saga's, a speaker erasure's release or mining
of a held document, or the cascade's after an erasure removed a document, that takes both
names deletes every edge of its keys rather than writing them `deleted`, and leaves
nothing under either name. One that keeps the row in the shadow a person or a process
stands behind writes them `deleted`, with the label and the mark a purge under any other
cause writes, so the pass judges that row; once it takes the row, under the shadow's name
alone or with the row living on under the namespace's name, the pass deletes them too, at
a later turn where that delete fails. One that took the namespace's name alone, on an
earlier build or a build N-1 replica ([rolling upgrades](rolling-upgrades.md), rule 1507),
deleted every edge too and left a key with no edge at all in the shadow, which its edges
cannot tell from a decision whose edges the cascade dropped when its documents left with
no privacy cause, which stays served. Of a page's keys with no edge whose newest version
there is over an hour old, the worker reads three records of such a purge
(`decision_residue.recorded_by_erasures`), each counting only while that version is at or
before the time it gives:

- A completed speaker erasure's `decision` item (`ledger_reads.decisions_erased`): the key
  in the saga's list of the decisions it purges (`loom.speaker_erasure_items`), under an
  erasure that ClickHouse's ledger (`loom.erasure_requests`, within its live 89 days)
  holds as a completed speaker erasure. Its time is the later of the start of the
  erasure's decisions step, which its row's `detail` records (`decisions_started_at`,
  `ledger.decisions_started`, read for the erasures that recorded a key of the page; the
  request's time on a build before the step recorded it), and the item's record in
  ClickHouse (`speaker_items.recorded_decisions`): the saga purges a key after it records
  it, a late extraction it finds after the step started too
  (`speaker_decisions.late_edges`), and a run that records it again purges it again. Under
  the Postgres authority a read of the items writes back to ClickHouse those it lacks
  (`speaker_items.page`), which a build before this one stamped at that read, which may
  follow the purge, and this one at the request where ClickHouse holds no row of the item
  (stamped at the write where it replaces another value, so `FINAL` reads the new one). So
  there the step's start alone bounds the versions taken whole, and the item's record those
  judged as a residue key of a privacy cause, as a wait row's are below. Under that
  authority Postgres's ledger (`loom.erasure_ledger`), which keeps no speaker run's
  `detail`, and its copy of the items are read too: an erasure either ledger holds
  unfinished counts for none, and one only Postgres's ledger holds counts from its request.
  Of several erasures that recorded the key, the latest time counts. Up to the time that
  bounds it whole, the key is taken whole, a frozen row too, as the saga's purge takes
  every version and copy (`speaker_decisions.purge`). The ids and keys are bound a form
  field's worth a statement.
- A speaker erasure's wait row for a held document that names the key among its
  `decision_keys` (`ledger_reads.decisions_released`, `hold_waits.speaker_decision_keys`):
  a decision the release of the document, or a mining of it while it was held
  (`speaker_saga.after_mined`), purged for the erasure. Its time is the row's newest
  write. Each write that adds a key is followed by a purge of every key the row names, but
  a write that adds none (a hold's change, the release's end) is not, so the time may
  follow the last purge: the key is judged as a residue key of a privacy cause, and a
  served row with a version there that neither the extractor nor a worker wrote
  (`decision_sources.written_by_people`) reads as restored and stays, its history
  redacted.
- The cascade's audit of its purge: a `decision.cascade` row under the namespace, action
  `deleted`, cause `erasure`, naming the memory id of the key's newest version in the
  shadow (`decision_sources.erasure_purges_audited`, which binds the audit's sort key from
  the oldest such version on). Its time is the audit row's. A process keeps, with its
  turns in the namespace, when its last whole walk through the shadow's pages started and
  the memory ids the audit named (`decision_residue.AuditMark`): an id named is not read
  again, and a later walk's read of a key starts a day before the last whole walk did, or
  at the key's version, the later. An audit row readable more than a day after its time is
  found only by a process that had not walked the shadow. The key is judged as a residue
  key of a privacy cause; the record of a restore went with the edges, so a served row with
  a version there that neither the extractor nor a worker wrote reads as restored and
  stays, its history redacted.

Under the Postgres authority a version reaches ClickHouse's history once its commit is
published, in no fixed order, so a person's version whose delivery is parked could be
missing there while a later version is in. Before a turn reads a history a person's version
keeps a row by (the shadow's, for a wait row's or an audit's key, and the one under the
namespace's name, below), it waits at the delivery barrier of the namespace's name and its
shadow until ClickHouse holds every memory row committed under them
(`decision_residue._published`, `pg_validation.admit_review_rows`). While a delivery there
is parked or still owed past the wait, or Postgres does not answer, the turn holds those
keys: it logs the namespace, counts them (`residue_waiting`, not public) and moves on, and
the keys stay on the shadow's pages for the next walk. A parked delivery anywhere under the
two names holds them until it is released. The wait can publish a person's older version
just before the turn reads it, so that history, and the authors of the texts after it, are
read at sequential consistency (`decision_sources.written_by_people`,
`decision_residue._authors`): a replica that trails would leave the version out.

A key written since its record and one with no record are left. A key whose head in the
shadow is a move's tombstone is judged as above, and its row living on under the
namespace's name is judged as a privacy cause's, never taken whole: the saga's purge took
every version under that name, so that row was written since. Where a person wrote the row,
or a version of it there, it reads as restored and stays
(`decision_residue._brought_back`): a namespace's restore of a snapshot taken before the
purge brings the memory back with its id, under the restoring person's name. The history
there is read at sequential consistency, as the row is, so a version written seconds before
counts (`decision_sources.histories_here`). Under the Postgres authority the row is read
from Postgres, and that history after the wait above. A key whose history there lacks the
row's version is held, counted and logged as one whose head is at another version, but for
a row whose versions the memory retention window removed while its own expiry keeps it
(`decision_residue._aged_out`): one the extractor wrote is judged by what the history
holds, and one another writer wrote reads as restored, since a namespace's restore keeps
the snapshot's `created_at`, which the versions written over it keep, so the window can
remove a person's restore with them. A row there newer than `SETTLE_NS` holds its key for
the next walk too, as a key of the shadow that new is not read as residue: a mining writes
its row before its edge, which the page may not have read, and the edge lands long before
the next walk. A move's version there names the last writer before the move, a pinner among
them, so such a row reads as restored too; the pass keeps more than it must rather than
purge a row a person brought back. Where the pass keeps that row, its history redacted as
above, the history in the shadow of a key the saga takes whole also loses every version up
to the move's tombstone the page read, a person's and that row's own text too
(`decision_purge.stating_under_other_name`'s `every_through`): the move's tombstone keeps
the decision's text, and the saga asked for every version there up to its bound, which the
tombstone is within. A version written there since, such as a person's move back and edit,
came after the saga and stays. What the redaction scrubs by the text is the shadow's, so
the row keeps its text and its records under the namespace's name. The redaction is in
place and keeps each version's hash, and the rows stay: the shadow's history is what leads
the pass back to the key, the row's author is read there first by that hash, and the
redaction under the namespace's name matches the extractor's texts there. So the key is
judged again at each walk, and once nothing keeps the row, it goes with the key's rows
under both names, over the rows the pass read under each, so a write since under either
leaves the key for a later turn. The records have limits. A saga's lives as long as the
erasure's ledger row, about 90 days after the request, a wait row 90 days after its
release, and an audit write fails open and the audit's retention drops rows, so the pass
finds no record of a purge past those, and a row it kept stays from then on, with the key's
rows in the shadow, whose texts are redacted. Under the Postgres authority a late
extraction the saga purged is judged as a privacy cause's, so its copy stays while a person
stands behind it, where under ClickHouse alone it goes whole. Each key taken is audited as
any residue key, `reason: source_removed:erasure`. A speaker erasure of this build counts
the rows of the keys it purged under both names in its census, and its purge takes both.

### Restore

`knowledge.restore` of a document a privacy removal deleted answers `restored: false`,
`reason: "purged"`, with `purge_cause` and `purged_at` (when the purge ran, or when the
document was removed while it is still to run), before `not_found` (a purged
document has no row left) and again under the source's claim, so a removal recorded
during the restore writes nothing back. A deferred removal answers nothing: its document
restores as any deleted one.

## A decision's version and digests

`server/memory/app/decision_targets.py` is the one read of a decision key's state
(`key_states`). It is the system's view, read over the whole namespace unless a caller's
read scope is given, and is never served as it is. A read scope bounds the rows, and so
liveness, the departure, the successor, the last user, whether a team row is live and the
versions the fingerprint covers. The key's records (the ordinal, the digests, the stage,
`success`, and whether the history holds the key) are read whoever wrote them.

| Field          | Meaning                                                                                                                                                                                                                                       |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ordinal        | The highest `revision` a record of the key stores, else the distinct record ids `loom.memory_record_versions` holds at the key. Each `decision.record` and each `decision.outcome` writes one, a re-record of the same text included.         |
| Claims digest  | 32 hex of a sha256 over the current record's scenario, outcome and reasoning and its alternatives in sorted order, each NFKC-normalized with every whitespace run one space and case kept (`server/memory/domain/decision_digest.py`).        |
| Outcome digest | The same over the realized outcome and `success`.                                                                                                                                                                                             |
| Live           | A decision row at the key is standing and neither ended nor expired; the shell an `anonymize` expiry leaves is not live. Under the Postgres memory authority a head the history does not hold yet counts as live, and the state says it lags. |
| Departure      | With no row live, how the last live row left: `superseded` (with the successor's key when it is a decision), `retired` or `expired`.                                                                                                          |

Stage, tags, a pin, a verification, the confidence, the decision maker, the run and
whitespace are outside both digests, so a change to them changes neither. The current
record is the key's active one, else the last one it held, so a withdrawn or superseded
decision keeps the digests of its last record. The record history
(`records.decision_record_history`) reads each record's latest row and answers the newest
record: the active one, else the one said latest (its `valid_at`, else when it was
written), then the one first written latest, with the version it was first written at.
It answers one row a key across the namespace and its derived shadow, and the caller's
label scope judges that newest record, so a hidden newest record hides the key and never
brings back an older record stored under the other name.
A rewrite in place keeps that version, and keeps the ordinal unless it changes the
record's stored `revision`. Liveness and departures follow the
upstream rule (`server/memory/domain/upstream.py`), the one memory notes use: a row that
lapsed in a span it was live in expired, else the version that ended it superseded or
retired it. A fingerprint over the versions read (each row version, the Postgres heads,
the ordinal and the newest record version) changes when a version reaches the history
after a newer one of the same key, though the newest version stays the same.

A caller is served a decision's text (`reader_view`) only when it holds the viewer role on
the namespace, a decision row at the key lies in its read scope, and the identity that
wrote the record served lies in that scope too: a key's one active record may be another
identity's than the row the reader holds, and no older text is served in its place.

Each decision a caller may read goes to the run's record beside the reply's own rows
(`request_work.note_served_aside`): the rows in its read scope that make the key readable
and name its last writer, and the record whose text is served, each under the name it is
stored in and with its label columns. The read of the active records also takes the
label columns of each record's writer's memory row at the key, whatever that row's type,
when the caller's label scope admits the row (`active_decision_records` with
`writer_labels`), and the view notes that row beside the record: a `memory.set` can
rewrite the row under another type, and the decision rows the view reads then do not
hold it. On ClickHouse a scope that leaves rows out by a removal, by a summary it cannot
read or by reading shadows alone (`LabelScope.narrows`) judges the record by that row
too (`record_writers.writer_hidden`), so the row noted is the row judged; under any
other scope the record is judged by its own label, and a writer's row the caller cannot
read, such as one in a shadow set it does not read, is not noted. Under the Postgres
authority an active record's label columns are those of its writer's memory row at the
key, which the head is judged by (`pg_records.kind_heads`). So a `knowledge.get` whose
Rests on list or decision marks name a decision of another namespace records that
namespace, and a decision stored in a derived shadow records its label set, whatever
rows of its own the get notes. A decision the caller cannot read notes nothing of its
own, and the successor of a get's departed Rests on key is read only once that key reads
readable, the one case its entry serves it; a write's `not_live` key, which the write
found a row of its writer's at, reads its successor whatever its view. A readable view
its caller reads is noted whether or not the reply serves it, which over-records the
run's record and never under-records it: a page reads a decision part's successor in the
same round as the part, a get whose answer cuts its frontmatter reads every entry of its
parse record, a write's warnings read every part of the open mark, and a confirm reads
the views it is judged by and serves none of them.

How a decision left and which decision superseded it come from the rows the caller reads.
A document's Rests on list and a write's `decisions` warnings read them with
`reader_states`: in a namespace where the caller holds the viewer role, the rows of its
read scope that its label scope admits, under the request's per-item limits. A write
judges whether a decision it names is live over the whole namespace's rows, its writer's
among them (`resolve_refs`). When none of the writer's rows is live, it stores and answers
`not_live` with the departure of those rows alone (`key_states` under the writer's scope)
when one of them was ever live; otherwise `unknown`. Under a narrowed scope the
namespace's read looks up no successor, which no answer takes: the writer's state, its
successor included, is read over its own rows. The Rests on list words that stored
departure only when the reader's own state names none. Another user's or session's row at
the key, or a row the caller's labels leave out, changes neither the departure nor the
successor, nor whether the successor's key is read. A scope that does not resolve, or a
namespace without the grant, reads no state.

A write judges liveness over every user's rows at the keys, so the rows and bytes of the
ladder, its state statement and the moves read grow with another user's rows there. That
read decides the answer and the state a linked key's edge stores, so it is counted work,
not private work. A view or a state of a decision (`reader_view`, `reader_states`) reads
the key's records whoever wrote them, so their rows and bytes grow with another user's
record at the key. A caller narrowed to a user or a session reports none of these figures:
its request holds its store figures back as the transports admit it
([the request ledger](labels.md#the-request-ledger-of-labelled-rows)). A caller that reads
the whole namespace, in an org that holds no labelled row, keeps its figures.

Two reads find what changed in a namespace at the cost of its change rate, whatever number
of its keys a caller follows:

- `changed_since` answers the decision keys whose rows (`loom.memory_versions`) or records
  (`loom.memory_record_versions`) took a version after a cursor, oldest first by (version,
  key). The two statements are cut at their limit independently, and the answer stops at
  the smaller cut point, so a change only one of them sees is read by the next call. A
  cut inside one insert's run of equal versions resumes after the last key read.
- `lapsed_since` reads by range the keys whose live rows' `expires_at`, `valid_to` or
  `invalid_at` falls in a window, and the next such time after it: nothing writes a row
  when a stated end or an invalidation passes, so no version marks it. An expiry that
  demotes the row is no lapse, since the row stays served.

## Superseding across keys

`decision.record`'s `supersedes` (`server/memory/app/decision_supersede.py`) retires the
rows of the decisions it names behind the decision the call wrote, as same-key
supersession retires a key's older rows (`key_supersession.supersede_same_key_rows`):
the retirement intent, `supersede_duplicates` read-your-writes with the retirement
tracker's `skip`, the `memory.auto_supersede` record of what retired, with reason
`decision_supersedes`, and the review of a row that stands above its successor
(`refuse_outranked`). Two things differ: the caller names the keys, and the caller's
authority bounds what retires.

- **The read**: the live decision rows of the keys inside the caller's read scope and
  label scope (`key_supersession.live_rows`), and the rows there already superseded behind
  the new decision's row. A row the caller's labels hide is left out and stays live. A key
  outside the read scope, whose live rows the labels all hide, with no live row, or not
  shaped as a decision key answers `unknown`, worded as one, so the answer never says that a decision the caller
  cannot read exists. A key whose rows already left behind the new decision answers as
  superseded, so the same call sent again after it failed partway still closes the key's
  record and names its resting documents. A retirement the re-read could not confirm
  counts for no key: the call answers 503 `BACKEND_UNAVAILABLE`, and the same call sent
  again finds the row behind the new decision or retires it again.
- **The permission**: the writer role on the namespace, the role of every Revise. A row
  retires when it is the namespace's (no user and no session) or the caller's (their
  user, in no session or the call's). Another person's row, or the caller's from another
  session, is answered `not_permitted` and stays live; its writer supersedes it. A pin
  or a lock holds as it does against every retirement across keys
  (`lock.refuses_cross_key_retirement`), and a row that outranks the new decision goes to
  review beside it, unless a person who read both accepted a suggestion that the new
  decision replaces it (`chosen`,
  [link suggestions](memory-architecture.md#link-suggestions)). The rows that may retire
  do even when another writer's row keeps the key live; the key is then answered
  `not_permitted`. An accepted suggestion retires only the rows its acceptor was shown,
  and nothing at a key that holds any other live decision the acceptor reads; a decision
  the acceptor's labels hide does not hold the key back. The suggestion pass suggests no
  decision at a key that holds another live decision (`shared_keys`): it runs with no
  caller bound, so it reads every row of the key, a hidden one included. A new decision the namespace's review rule
  stored as a proposal reads and retires nothing and answers every decision key it names
  other than its own `not_permitted`: no read serves it until a person accepts it, and a
  decision it named would otherwise stop being served with no successor served in its
  place.
- **The record**: once no row of a key stands, its record closes `superseded`
  (`tombstone_kind_records(status="superseded")`), not deleted. That close counts
  only rows in a live status as writers; a delete's close counts a superseded row as
  one, so the record of a row a conflict resolution retired stays active. `key_states`
  then reads the key's departure as `superseded`, with the new decision as successor.

When a call changes a decision (a key it superseded, its own key when the claims digest
moved, or the outcome digest on `decision.outcome`), the answer names the documents that
rest on it (`server/knowledge/app/resting_documents.py`). Reads of
`loom.document_link_targets` for the keys take the documents in (namespace, source_uri)
order, 1,000 rows, then twice as many each time up to 10,000, each from the last document
the one before took, until they hold 1,000 documents that `link_targets.readable_rows`
lets the caller know of, or the rows end. A document the caller may not read takes no
place among those 1,000. Each read compares its cursor column by column; a read of one
key reads the rows it takes and up to three granules of each part around them, and a read
of several keys reads every row of each past the cursor, every version and ended edge
included. For R documents resting on the keys, the reads number at most
5 + ⌊(R − 15,000)/10,000⌋. Their rows include documents the caller may not read, so
these reads, and the checks and withheld-copies reads of what they found, count in no part
of the request (`item_links_read.uncounted`). A check keeps what it notes only for a
namespace with a document kept, and only for the documents read up to the 1,000th kept, or
every document read when fewer are kept (`link_targets.notes_held`): a read takes a fixed
number of rows, so documents the caller may not read decide how far past the 1,000th the
last read reaches. A document the caller may not read leaves no recorded check, audit row
or audience cut. The heads of the documents kept (`link_targets.document_heads`, no title
or text, following the Postgres document authority) decide the live ones and the count.
Then the titles of the ones listed are read, at most 20, and, where a field class is
hidden from the request, the item values those titles are masked by. The heads, titles and
masking count as the caller's own work, so a document the caller may not read changes no
figure of the request. A listed document the titles read no longer finds is named by its
source_uri, so the list and the count agree. A readable document past the first 1,000 is
neither listed nor counted.
`memory.backlinks` answers the same list for a decision key, up to its `limit`.

A call that revises its own key's claims stores them with the record, so the same call
sent again after a later step failed finds them stored and names none of the documents
resting on them. The failure names them instead: a `DEPENDS_ON_NOT_LINKED` or a failed
supersede carries `resting_documents` and `resting_documents_total` in its detail, and
its message ends with the resting sentence for its own key (`n documents rest on <key>,
which this call changed: …`). A client that resends the failed call on its own (the
Python, TypeScript, Go, Rust and Ruby SDKs do by default for a 5xx of an idempotent
op) gets the resend's answer, which names none of them: `memory.backlinks` on the key
lists them.

## Versions and their sources

A decision key's versions are the records of its writer: the active one and the
superseded ones, each with its `valid_at` (when it was said) and when it was written.
They are ordered by said time, the write time standing in for a version with none, then
by write time, as the record history orders a key's records. The current version is the
active record, the one the record history answers as the key's newest.

| Store                                                        | What it holds                                                                                                                                                                                                                                                                                                                                                                         |
| ------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Record keys (`SCHEMA_FIELDS`, optional)                      | `decision_maker_basis`, `decision_maker_ref`, `owner`, `owner_basis`, `owner_ref`, `due`, `due_basis`, `due_text`; `scope`, `origin_item`, `source_gone`, `rederived_from`, `scrubbed`, `revision`. A namespace's schema gains them on its next decision write.                                                                                                                       |
| `loom.decision_sources` columns                              | `said_at` (when the source said the decision: its outcome quote's time, else its item time), `speaker` and `speaker_keys` (the outcome quote's speaker as the source holds it, and the speaker's person keys), `record_ids` (the versions it supports), `scope`, `stance`. Each quote may name the version it supports.                                                               |
| `loom.decision_proposals`                                    | A version a source stated that waits for a reviewer: the record it would supersede, the proposed record and the class its statement declared, the source and its quotes, its state. A key holds at most one pending proposal.                                                                                                                                                         |
| People tags (`decision:owner:<key>`, `decision:maker:<key>`) | One per person key of the current record's owner and decision maker, on the decision's memory row. Reserved tags: a caller's are dropped in any case and the stored row's kept.                                                                                                                                                                                                       |
| Window tag (`window-expires:<UTC time>`)                     | On a decision mined from a copy of a rolling source, on its memory row: the earliest end of the windows of the rolling copies it rests on, which the governance pass purges it before ([rolling sources](source-governance.md#rolling-sources)). Written only by the extractor (`decision_schema.window_tag`); reserved: a caller's is dropped in any case and the stored row's kept. |

A person is stored as a name in the plain field and as a compact JSON string
`{name, keys, group}` in its `*_ref` field: the person keys (keyed hashes, never an
address) and, for a team, its group's entity address. A basis says how the field is known:
`stated` (quoted from a source), `field` (read from a source's own field), `asserted`
(sent with no support), `reviewed` (sent by a person signed in) or `self` (the writing
agent, for the decision maker only). A read (`decision_people.read_people`) serves a
decision maker equal to the extractor (`loom-decisions`) as no one, one equal to the
writing agent with no stored basis as `self`, and a ref it does not read as the stored
name alone, with no person key and no group. A read takes a person's name, keys and group
from a ref only when its text is of a form the read and the stored people-field match
(`record_rewrites.ref_holds`), which reads a ref's `keys` in ClickHouse, cannot read
apart: a JSON object that names no member twice, whose members are each a text or a list
of texts, with no unpaired surrogate in a member name or a text and no character around it
but the spaces JSON allows. Every ref a decision write stores is such a text; a record
write can store another text as a ref, which a read does not read. The record reads
(`memory.record.query`, at any time, and `memory.record.history`) serve the record of a
decision whose maker is the extractor with an empty maker and no maker basis or ref, each
of those fields `absent` (`decision_people.served_record`). `memory.record.conflicts`
leaves out the maker, maker basis and maker ref rows of a fold whose prior or incoming
record names the extractor (`decision_people.served_conflicts`): as served, that record
holds no maker, and an empty field disagrees with nothing.

An older build stored the extractor as the decision maker of every decision it mined. Once
every live server runs the build that never stores the extractor as a maker
(`decision_categories.DECISION_CATEGORIES_MIGRATION`, read by
`decision_gates.maker_backfill_ready`), the lineage worker's pass empties it
(`server/memory/app/decision_backfill.py`) after its namespace ring, in the time the ring
leaves: at most a fifth of the pass's deadline, and never past 80% of it, past which the
ring starts no namespace, so the ring's retirements and privacy purges come first. Org
after org, it selects up to 500 decision records at a time whose `decision_maker` field
row holds the extractor, by `(namespace, record_id)` after a keyset cursor kept in the
pass's stored cursor. It reads the field rows through their `value_string` bloom index,
never a record's JSON, without `FINAL`, so a page reads about its own granules wherever
the cursor stands, and keeps the records whose field row holds the extractor as it stands
(`FINAL`, at the page's ids); a row a rewrite replaced and no merge folded yet only moves
the cursor. Each record of the extractor's identity among them is read again under its
decision's review lease, never waited for, and rewritten by `restamp_records` without
`scrub`, with an empty maker and no maker basis or ref: an insert at a higher version, so
no mutation is queued. A decision record names no memory row, so the lease is the one of
the live row the extractor holds at the record's key, read for the whole page at once; a
deleted decision has no live row and takes no lease. A record whose JSON no longer names
the extractor while its maker field row still does (a rewrite whose field rows did not
land) is rewritten as it stands, which writes its field rows again from the JSON. A record
another writer wrote is left as it is, and so is a field row an older build's erasure
stamped. A key whose lease another review holds is left, and so is every key from one a
store refused for overload or that the share's time reached: the page's cursor stops
before the first key left, and the next pass reads it again. The record-time history keeps
the earlier rows, which the record reads serve with an empty maker as well; a conflict row
that names the extractor is not rewritten, and `memory.record.conflicts` leaves it out.
The decision's memory row is not written, since its statement names no maker. A round that
has passed every org starts again a day later, for an org that was suspended during it or
a record an older build wrote during a rollback; a cell gate shut during a pass keeps the
cursor on the org it reached. The pass's outcome counts `makers_emptied`.

`decision.record` stores the decision maker it is sent (the calling agent when none), the
owner and the due date, each with the basis `decision_people.record_basis` gives: `self`
for a decision maker that is the calling agent, the writing principal or one the server
proved (`question.answer`'s answerer, an in-session answer's person), `reviewed` for a
field a person sends from their own session, `stated` for one the call's evidence states,
else `asserted`. A call under the extractor's own name stores no decision maker, whether
it sends none or the extractor's name: the extractor stands in for no one. It stores a
decision maker or owner the call sent with the person keys of the person the value names
verifiably (`decision_people_resolve.identify_sent`): an email an account holds verified
(`person_identity.identify_principal`), or a person address whose record the caller reads
(`person_identity.keys_of_address`), at most 16 keys each. The value sent stays the name,
the writer's own text: no person record's name is copied into a decision whose readers
need not read that record. Any other value, an email no account holds verified included,
is stored as a name with no keys, so a caller cannot link a decision to a person by typing
a name, and a failed lookup stores the name too and notes
`decision_people: person_unread`. The row's people tags are those keys. `memory.get` and
`memory.get_by_id` serve a decision's people fields from its active record, one read per
namespace of the page (`decision_trust.trust_fields`), as the decision rows serve them.
Each read serves a keyed person's address as the reader's own reach resolves it
(`person_identity.addresses`, through `decision_people_resolve.served_addresses`), in one
lookup for the page that makes no read when no person of the page holds keys; a failed
lookup serves no address and notes `decision_people: person_unread`. The answer of
`decision.record` also names, in `people.unlinked`, the persons stored as a name alone,
except a `self` decision maker: the writer, which no sent address links.

The evidence check (`server/memory/app/decision_evidence.py`) runs before the call reads
the decision or writes anything, once the decision's fields pass the blacklist. It reads
each reference's document as `knowledge.get` serves it: the namespace's own head the
request's label scope admits, under the namespace or its derived shadow
(`source_claims.served_documents`), else the copy in one of its mirrors the caller's
access list admits now (`source_documents.admitted_copies`). It reads the turn map and
the text at the revision found, as the review queue does (`discussion_reads`), and a
copy's as `source_documents.get` reads its text: as private work
(`server.core.diagnostics.private_work`), with sequential consistency, so the replica
answers the revision the admission read. Of each document it reads the turn and its
neighbours or the turns within 30 seconds of an offset, at most 6,000 characters of them,
the named turn or those said across the offset kept first, and makes one model call
(stage `decision_evidence`) bounded at 10 seconds that quotes the words stating each
field, as private work once the request planned a mirror read, as `knowledge.synthesize`
calls a model. Each document whose turns were read is noted as the request's read, with
its revision and label columns and a mirrored copy as a served item
(`read_receipts.note_document`), so the run's record holds them beside the call's own
namespace. A quote counts only when it is found in the window, holds at least 12
characters and a word beyond the value and the turns' speaker labels, and names the
field's value. A namespace whose read check cannot run, like a mirror's admission that
cannot be checked, leaves the evidence unread, so a reference the caller can read is
never dropped unsaid. While model calls are off, for the deployment
(`LOOM_LLM_PROVIDER=none`) or the org, or while the org's switch cannot be read, the check
reads no reference and leaves the evidence unread as well.

The row writer of every decision write (`_write_decision`, behind `decision.record`,
`decision.outcome` and a `decision.review` correction or accept) drops every tag under the two
people prefixes that its caller passes, in any case, adds the people tags of the record
it writes, and writes them as the row's owner of those prefixes
(`record_kinds.state_writer`), so they replace the stored row's. Once every live server
runs the revision migration (`decision_gates.revision_ready`), it stamps the record's
`revision`: the key's ordinal plus one, read from the record history
(`records.held_decision_record_history`) with sequential consistency before the row
write, which adds no record, so a read that fails writes nothing. A build before it
writes a record with no revision, or with the revision of the record it replaces, so no
key holds a stamp beside such a build. The write holds the key's record lock
(`records.decision_record_lock`) from that read through the record write, so two writes at
one key stamp successive ordinals; a review that names a version holds the lock through
its confirmation, and its write runs inside it. No reader needs a revision to be unique:
every write moves the newest record version, which the key's state fingerprint holds, and
a document's decision mark is decided by the claims and outcome digests
(`decision_marks.classify`), not by the revision. A value the write keeps from a stored
record that its field refuses, such as a `confidence` that is no finite number, is left
out where the version's record is composed, before a tag is built from it
(`decisions.restated`): a value of the record an outcome or a correction replaces, of the
proposal an accept writes, of the record a narrowing copies (`copy_version`) and of the
current record a version a source states takes its scope from, as the current version, a
history one or a proposal. A kept value is told from a sent one by its field's name, never by
comparing it with the stored one: each write names the fields its caller set, so a value it
keeps in another form than the stored one (a text stripped, a person read back, the
alternatives cleaned) is left out all the same, and a sent value equal to the stored one is
judged. The version stores that field `absent` and the record it supersedes keeps the value,
so the write answers no refusal for a field its caller did not send, and a row whose write
builds a success, failure or category tag (`decision.record`, `decision.outcome`, a version a
source states) carries none of a value its record leaves out; a correction, an accept and a
narrowing's copy keep those tags of the row they read. A person's name left out takes its ref
and basis with it, since a read takes a person from the ref first: the version names no such
person and its row carries no people tag of theirs. A value the write sets itself is judged as
a record write's, before the row is written (`decisions.check_values`), so one a field refuses
stores neither row nor record. `decision.record` judges the values its people step does not
set before that step, which can call a model, so a call refused for one of them pays for no
model call. A success or failure tag is built only for a `success` that is a boolean, as every
read of a decision takes its verdict. A history version's record is checked before the version
said before it is closed, so a refused one closes none.

The extractor calls `handle_decision_record` with an internal `people` keyword, never a
wire field: it stores the people its quotes passed as given, with no evidence check or
basis rule, so a mined decision maker is the one a quote names or none, never the mining
agent, and no people field is stored before `decision_gates.people_ready` holds
([a conversation's decisions](../features/knowledge.md#a-conversations-decisions) gives
the attribution rules).

Two reads serve every consumer, each as a decision statement (`ch.decision_reads`):

- `decision_versions_read.versions` answers, for each writer holding an active record of
  a key, every version of that writer's decision at the key, under its decision key,
  oldest first, keys in batches of 1,000: its texts, its people fields, its edges (those
  whose `record_ids` or quotes name it; an edge that names none supports the active
  version) and the memory versions that hold its text (every one stating it, and the one
  written with its record when no record states that one,
  `redaction_lineage.versions_of_records`, over every version its writer holds of the
  key), and optionally that writer's pending proposals at the key after them.
- `decision_people_read.naming` answers the decision keys of some namespaces whose rows
  not deleted carry a people tag of any of a set of person keys, with the fields that
  matched, by `(namespace, key)` after a keyset cursor, served by the `tags_skip` bloom
  index, 500 namespaces a statement. An expired row, or one whose stated end passed,
  counts, since a read that serves decisions applies its own liveness to the keys. A row
  the caller's label scope hides counts for no key: the read takes the request's label
  condition on each row's newest version.

Two record writers sit beside `write_record`. `write_closed_record` inserts a version
that is not the key's active one and supersedes nothing. `restamp_records` rewrites
records of one key in place: each is written again under its id at a version above the
one read, with every field row, and lands only while the record is still at the version
its caller read; a record moved since is left for its caller to read again. Without
`scrub` that insert is the whole write: both record tables serve the new row under
`FINAL`, no mutation is queued, and the record-time history keeps the earlier rows, so a
read at an earlier time serves what it served then. With `scrub`, the erasure form, a copy
of each new row is kept in the record-time history at the version its record was first
written at, so the record keeps the stamp by which a redaction pairs it with a memory
version, and the records' other rows below the new version in the three record tables and
the conflict rows naming them are then deleted, one lightweight `DELETE` per table for the
call, and an emptied required field is written `absent`. Without `scrub`, a change that
empties a required field beside a `value` row of the field is refused, with nothing of the
call written, while the record's stored JSON holds a value of it or reads as no object
with a member, and in the second case the row is the value's only copy. A change that
would leave the key two active records is refused, and a call that sets a status lands
whole or leaves every record: its insert lands only while every record still stands at the
version read, judged in that one statement, so a swap of the active record never lands
half over a write that landed before it. ClickHouse holds no lock of the key and the
rewrite takes none, so another write of the key can still land inside the statement unless
the caller holds that write's lock; a caller that sets a status serialises its writes of
the key. Under the Postgres memory authority the key's held head and the pending
`record.publish` rows of the records are rewritten first, under the key's record lock, and
a record the authority holds at another version than the one read, or one made active
while the head is a record the call leaves, is left for its caller to read again; a record
made active on a key that holds no head becomes its head. In either form a value a change
brings is judged as a write's, and one the stored record already holds that its field
refuses is carried, not refused: a field row that holds it is written again as stored, and
with no field row the value is written `absent` and null in the record's JSON, so one such
value never leaves a key's records unwritten. A field the record stores `unknown` or
`rejected` is written again in that state, with its evidence id, while its value is empty
or the stored one; a value the change brings to it is written as a value. A field the
record stores `absent` is written `absent` again, with its evidence id, while its value is
empty. Beside a value in the written JSON it is written as that value, with no evidence
id: a rewrite whose record row is written and whose field rows are not leaves an `absent`
row beside the value it brought, and the next rewrite repairs it. The same failure over a
field stored `unknown` or `rejected` is not repaired: the next rewrite finds the value in
the stored record and keeps the field's state. The same failure of a rewrite that empties
a field leaves a `value` row beside no value in the record's JSON, and the next rewrite
that brings it no value writes the field `absent`, a required one included. A record write
that sends an empty text as a value stores the same, and a rewrite writes that field
`absent` the same way. The JSON a record write or a rewrite stores holds an infinity or a
NaN as its text, which keeps it text ClickHouse's JSON functions read.
`decision_sources.stamp_versions` empties the quotes that support only some versions (a
quote naming no version supports its edge's versions, or the key's active record on an
edge that names none) and, on an edge left with no quote or supporting no other version,
the speaker and its person keys; an edge the stamp would not change is not rewritten.

A writer settles a key's pending proposal with `decision.review`
(`server/memory/app/decision_review.py`), under the decision's review lease, and only
while every live server runs the lineage migration. An `accept` names the proposal and the
`content_sha256` of the head the caller read, and is refused `proposed_revision_stale`
unless the proposal's `base_record_id` is still the active record. It names the base
version on each of the key's edges that names none (`decision_sources.pin_edges`), writes
the proposed record as the next version under the writer's identity through
`rewrite_decision`, said at the proposal's `said_at`, with its `field` and `asserted`
people fields `reviewed`, records a `correct` review naming the fields it changed, and
turns the proposal `accepted`. The version is the proposal's record as stored, the words
of its source: an accept takes no `fields`, so the reviewer changes none of them. Its row
and its record therefore store the strictest of three classes (`kept_class`): the class
the proposal stores, which its statement declared, the row's and the active record's. The
words of an `external` source accepted over a decision written in Loom are stored
`external`, as the version that statement writes directly is. A proposal that stores no
class (its statement declared none, or a build without the column stored it) is written
with the other two alone, unless its source is a pull request: its statement is then read
as `external`, the strictest class a pull request's statement declares. A class Loom does
not know is read as `imported`, the proposal's as the row's and the record's. A `decline`
writes no version and no review record. Either stores when it was decided on the proposal
(`decided_at`) and never who: a proposal is mined text, and the reviewer's act lives in
the review record and the audit row, which name the proposal and which an erasure of the
reviewer reaches. A correction stores each people field it sends as `reviewed`, an owner
or decision maker keyed as the person it names verifiably
(`decision_people_resolve.identify_sent`), and turns those it leaves that are stored
`field` or `asserted` `reviewed` too. A confirm restamps the people fields stored `field`
or `asserted` as `reviewed` through `restamp_records`, conditioned on the record version
read under the review lease (`RecordChange.read_version`), and names those fields in its
review record's `fields`; a record another rewrite changed since the read is left as it
stands. The same person's confirm sent again writes no record and restamps what the first
left, as it does after a confirm made before `decision_gates.people_ready` held.

## Versions and scopes

A mined decision is one record per scope: the namespace its rows live in, or a per-item
document's list origin in the namespace's mirror ([per-item decisions](#per-item-decisions)),
and a decision record names it in its `scope` key ('' for the namespace). Before the
extractor writes a candidate under its own key, it places it among its own decisions of
that scope (`server/memory/app/decision_lineage_write.py`). Another writer's decision is
never a target, nor is one a person marked wrong (a Contract no source revives), nor a key
this document already holds an edge on, so a document mined again never restates itself
and costs no model call. Mining is a derivation leg ([labels](labels.md#derivation-legs)):
every row a candidate writes carries one label, derived from its document's served row and
every decision the model is shown beside it (`CandidateReads`), so a decision read under a
removal passes the removal on to what the candidate writes. A candidate is placed only
onto a decision whose row carries every removal of its document's label and of the other
decisions shown, so its edge, version or proposal reaches no reader its label leaves out;
what the target alone passes on, its own readers pass already. A candidate whose label
carries a removal that no link scope holds is compared with no decision of another link
scope. A decision the document is one of several sources of, or a decision of the
document's own that the run leaves as it is (frozen, or holding an outcome), whose row
lacks one of the document's removals, is left as it stands (`deferred`): its edge is
neither refreshed nor given a change.

1. **Search.** The decision under the candidate's own key, then the five closest by
   meaning whose active record is the extractor's and names the candidate's scope, each
   ranked by the extractor's own row. A decision a person marked wrong, or whose row
   lacks a removal of the document's label, is left out before the five are taken, so it
   holds no place a target could. They are taken from one `memory.search` over every
   writer's decisions, cosine alone, which the extractor's check for a frozen
   restatement under another key reads too (`CandidateHits`), so a candidate is
   searched once. When that search comes back full with fewer than five of the
   extractor's decisions, other writers' decisions may have crowded them out, and a
   second search over the extractor's decisions alone finds them.
2. **Label.** The model is shown the closest decision found, the one under the
   candidate's own key when there is one, and each farther one that passes on nothing
   past it and the document (`_shown`): a farther decision that would add a removal is
   left for a second call (step 3), so it never keeps the candidate off a closer one that
   lacks the removal. Before the model reads them, the decisions shown join the
   candidate's label: one that passes on nothing the document and the decisions read
   before do not costs no derivation; else the label is derived again from all of them
   (`decision_label`). A joined label that names a namespace shows the model none of them,
   and the candidate is new. One that cannot be read yet (`derivation_pending`), or that
   carries removals before every live build keeps them on a decision's record, defers the
   candidate with no model call as a label wait (`ExtractReport.label_wait`), which the
   mining worker waits out with no try counted, as it waits out its document's. Since the
   run made its other model calls first, such a wait counts a try once the document has
   waited for that label `failures.GIVE_UP_PASSES` times in a row at its revision, and a
   wait for the fleet mark is mined again only once the mark holds.
3. **Classify.** One model call (`LINEAGE_SYSTEM`, billed as the support check) reads the
   candidate's statement and passages beside each found decision's statement and answers
   `same`, `changes` or `different` for each, with the passages that show it. A verdict
   counts only when every passage it cites is found in the source's window; the most
   similar decision with a counted `same` or `changes` whose row carries every removal it
   owes (`_owed`: those of the document's label, and each removal of the joined label that
   another decision shown passes on) is the target. When there is none and step 2 left
   farther decisions out, a second call shows the model those, after they join the label
   as at step 2, and a target among them owes the removals that every other decision
   shown in either call passes on; so a candidate that restates such a decision is not
   written beside it. A lost call or a reply that cannot be read leaves the candidate for
   the next mining (`deferred`), and a call the org's hold refuses stops the run's
   writes, so the run retires nothing.
4. **Decide under the lease.** The target is read again under its review lease
   (`decision_review.review_lease`): its row, its writer, its active record, its edges and
   who wrote its current text. A target gone, rewritten by another writer, marked wrong,
   short of a removal it owes or holding another active record than the one the model
   judged since the search defers the candidate, and so does a busy lease. So does a
   stored edge of this document that a fresh edge never replaces (refused, erasure-stamped
   or kept), before anything is written, and so does a served target whose own edges mark
   a person's restore the cascade has yet to keep on them (every one `retired`, or this
   document's among them: `decision_lineage_write._restore_unkept`): a version would write
   over the text the person restored, and the edge here would take the restore with it. A
   history version or a proposal whose record the blacklist refuses is refused as its
   current version's memory row would be, and one whose record holds a value a field
   refuses as that version's record would be, before anything is written. A history
   version lands only once the version said before it is closed at its said time, over the
   version read. The edge is written last, with the check flags a mined edge of its origin
   gets, found in the record it supports, and read back: one that did not land (this
   document's stored edge moved since its read) defers the candidate. A version or
   proposal is audited once written either way, the audit row saying whether its edge
   landed. A deferral that a mining of the same revision may settle (a reply that cannot
   be read, a busy lease, a target or this document's edge that moved since its read, a
   restore the cascade's next pass keeps) is reported as a transient refusal too (a
   `dropped` line), so the mining worker mines the document again rather than waiting for
   a new revision.

| Verdict, target                                                               | What the extractor writes                                                                                                                                                                                                                    | Report action |
| ----------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------- |
| `same`                                                                        | An edge from this document, stance `restates`, naming the current version.                                                                                                                                                                   | `restated`    |
| `changes`, said after the current version                                     | A new version (`write_version` in `server/memory/app/decision.py`): the active record, said at the candidate's said time, the memory row stating it with its people tags, the ordinal one higher; an edge, stance `changes`.                 | `version`     |
| `changes`, said before the current version                                    | A closed record between the held versions it falls between (`records.write_closed_record`), carrying the removals of the decision's row, the one before it closed at its said time; the memory row and the ordinal stay. An edge, `changes`. | `history`     |
| `changes`, after the current version, which a person or process stands behind | A proposal over the current version (`loom.decision_proposals`), pending when said after every pending proposal of the key, which turn `superseded` first; an edge naming the proposal.                                                      | `proposal`    |
| `different` for every decision found                                          | The candidate under its own key, as the extractor writes a decision.                                                                                                                                                                         | `written`     |

A candidate's said time is when its outcome quote was said, else the document's item time,
else now (`quote_turns.said_time`). Once versions are kept, every mined decision stores it
as its record's `valid_at`, a document's as well as a discussion's, so the first version
of a document's decision and a change another document states are ordered on one clock. A
document's decision mined before then stores none: the first change placed onto it gives
its current version the said time its author edge holds, its said time else its item
time, never before the start of a version it superseded, and re-tiles the intervals
(`decision_current.stamp_said`), before the change is placed. A
person or process stands behind the current version when
[the frozen rule](#the-frozen-rule) holds for its row, its outcome is recorded, or its
content author cannot be read. Before anything is written, each edge of the target that
names no version is pinned to the current version it supports (`pin_edges`): the document
that stated the decision then reads as one of several sources, and keeps supporting what
it said. An edge or row moved since the lease's read makes the placement read the target
again once, then defer. An edge placed on a current version marked `source_gone` takes the
mark off it: the version has a live source again.

The current version is the one said latest among the held versions, ingest time breaking
a tie, and the versions' intervals tile by said time: a version's `valid_to` is the next
one's start. `memory.record.query` with `as_of` over the decision schema reads the version
whose interval holds that time (`_DECIDERS_BY_INTERVAL`), so a version written out of
order answers for its own interval.

A decision keeps at most `LOOM_MEMORY_DECISION_LINEAGE_MAX_SOURCES` unfolded sources (50
by default). Past it, the earliest restating edges between the first and the latest are
folded in place (`decision_sources.fold_edges`): stance `folded`, no quote, speaker or
person keys, state and address kept. An edge that stated or changed a version is never
folded, and neither is a version's last support; a folded edge stays a source and takes no
room under the cap. A decision row serves `lineage_folded`, the count of its current row's
live and kept folded edges, when it is above 0. Each placement counts one
`loom.decision.lineage` with its outcome. Each version, history version and proposal a
placement writes, each said time it stores, and each settle of a decision's versions that
writes (a version retired, the active record moved or the memory row moved), leaves a
hash-only `decision.version` audit row: the key, the action, the records and, for a
placement, the source's namespace, its address's hash and whether its edge landed. A
placement's row, the row of a said time it stores, the row of a settle the extractor
writes when a document stops stating a decision, and the row of a settle the cascade's
version leg, a narrowing or a re-derivation's expiry makes carry the label of the
decision's row their writer read (a placement reads it under the lease, and it holds every
removal entry of the source's label), so only a reader of the decision is served them,
under `loom decisions extract` too, which notes nothing, and where a settle leaves the row
as it is ([audit rows of labelled rows](labels.md#audit-rows-of-labelled-rows)).

## Per-item decisions

A mirrored or observed source that is no person's connected account mines too
(`mining.mines_per_item`). Its switch is read from its controls (`mining_json`), as a
worker assignment's is, and never from its registration row's option. An add stores its
origin's default there, and controls that hold no switch read off. Its documents live in
the namespace's mirror, which opens to no token, and so do the decisions mined from them.

- **Scope and key.** A per-item document's scope is its list origin: the `origin` its
  stored access list names (the channel or team whose list the item carries), else the
  item's own address, which merges nothing across items (`decision_scope.item_scope`). The
  record stores it as `scope`, and the address of the item the decision was mined from as
  `origin_item`. The key adds the first 16 hex of the list origin's SHA-256 to the
  namespace key (`item_key`), derived at the first write and kept, so two list origins
  stating one decision keep two decisions, each read through its own list. Placement
  searches only the extractor's decisions of the same scope in the mirror, so a per-item
  decision never merges into a decision of the whole namespace or of another list origin.
  It is joined to no decision of another scope by a link either (`link_scopes`): a link
  would name it to readers its list does not admit.
- **Collisions.** A per-item decision's key carries its list origin's digest (`item_key`),
  and so does a narrowed one's once every live server writes a narrowing's key forms: a
  narrowing derives it from the namespace decision's key (`under_origin`,
  [narrowing a source](#narrowing-a-source)), for a part it copies and for a decision it
  moves whole with its memory id alike, but for a move begun before then, which goes on at
  the decision's own key, and a split begun before then, which goes on from its copy after
  the decision's whole key (`after_key`). Before then a narrowing, as an earlier build's,
  moves a decision whole under its own key and copies a part at a key with a second
  suffix, so a mirror may hold decisions at keys of the whole namespace and such copies
  (rolling-upgrade rule 1124), but for a move and a split begun once every live server
  wrote those forms, which go on at the keys they began at if that stops holding. A new
  decision of the whole namespace, from the extractor
  or from `decision.record`, takes the key it derives with no read of a mirror's
  decisions: the key a writer is answered says nothing of what a mirror holds, which the
  mirror's item lists may refuse that writer, and so it may share its key with such a
  mirror decision.
  A widening moves a kept decision from the mirror into the namespace with its key
  ([path changes](#path-changes)), so the namespace may hold a per-item key. A new
  per-item decision whose key the namespace holds takes the key with `~s` and 8 hex of its
  scope's digest (`decision_scope.disambiguated`), so the namespace and the key name one
  decision. The extractor reports, links and later reconciles the decision under the key
  it was recorded at. A key that holds the writer's live decision is a revision of it and
  keeps its key, and so is a `~s` key that holds one, even once the namespace no longer
  holds the plain key, so one statement of one scope stays one decision: a per-item one,
  and one of the whole namespace that an earlier build recorded at a `~s` key while a
  mirror held the plain key. With no live decision at the plain key,
  `decision_scope_keys.recorded_key` reads, side by side, the `~s` key in the decision's
  own store and, for a per-item decision, the plain key in the namespace; for a decision
  of the whole namespace it reads only the namespace's own `~s` key, and only once the
  namespace has had a mirror (`may_be_disambiguated`, one read of the mirror registry).
  The extractor finds such a decision before it places a candidate
  (`decision_scope_keys.revised_keys`): one keyed read per window of both keys of each
  candidate the support check keeps whose key the document holds no row at and no
  earlier window read, whatever the run may read, as that record write reads them, and
  none for a decision of the whole namespace of a namespace that never had a mirror. A
  candidate whose `~s` key holds a live decision of its scope, and whose plain key holds
  none, is placed and reconciled at the `~s` key, so a frozen or another writer's
  decision there is compared as a stored row, never revised blind. A run that cannot
  read the keys stops before it keeps the window's candidates, and writes and retires
  nothing. A per-item decision is the extractor's alone (`scope` is no wire field), so a
  `decision.record` answer names a `~s` key only for a decision of the whole namespace an
  earlier build recorded there.
- **Labels.** The decision is written under the mining identity and labelled for the
  mirror (`labels.derive_label` with the mirror as its target), with no item entry and no
  item set: the leg answers no request. Who reads it is the current list of its item, at
  each read, not its label.
- **Reads.** `decision.precedents`, the `search.query` memory section, `memory.get` by
  key, `memory.get_by_id`, `memory.history`, `memory.timeline`, the `decided_in` links of
  `knowledge.get` and, with `include_per_item: true` and a `mirror_cursor`, `memory.list`
  fold in the per-item decisions of the namespace's one live mirror (`decision_mirror`),
  each read described below the list. Each serves a decision only while the copy of the
  item it governs from (`origin_item`) is admitted for the caller, under the namespace's
  name with `access: "per_item"`; a refused one answers as missing and is never counted.
- **Precedents and search.** `decision.precedents` and the `search.query` memory section
  fold them in only for a caller's own read, under no audience, that may be served a
  mirrored copy at all
  (`source_access.serves_copies`): a request of no per-item scope and every audience read
  no mirror, a bot's group audience included, though its read is served copies through
  its bindings. A service token's read is planned as any caller's: the mirror is ranked
  for it, and it is admitted only a decision whose item's list is open to anyone or, for
  a bot, admits what its mappings name. `decision.precedents` reads the live mirrors of
  the namespaces it searches in one uncached read (`decision_mirror.item_mirrors`). The
  `search.query` fold, the other reads below, and a decision stratum's draw, its listing
  and its report take the namespace's one live mirror from a lookup kept per process for
  10 seconds (`decision_mirror.item_mirror`, `mirrors.single_live_mirror`), so a mirror
  another process registers is folded in up to 10 seconds late. The lookup only names the
  mirror read: admission is still decided per request, by a plan that reads the live
  mirrors afresh and binds the copies of the namespace's one live mirror alone, so no
  decision of a mirror that stopped being live within those seconds is admitted. Each
  read plans the namespace's per-item reads once (`source_access.prepare`), whatever the
  mirror's ranking found, since the plan marks the answer `mirrored`, and serves a
  decision only while the copy of the item it governs from (`origin_item`) is admitted
  for the caller. Admission comes before the
  answer's `top_k`: the mirror's ranking is read at the answer's search pool (`top_k` for
  `search.query`, twice `top_k` and at least 10 for `decision.precedents`, which leaves
  room for records with no outcome), then widened fourfold up to the search bound while
  fewer are admitted and the ranking filled it (`first_admitted`). It is not read while
  the plan admits none, or while the mirror holds no decision record
  (`Admission.holds_decisions`, one read that stops at the first row), which is read only
  once the plan is prepared, so the plan's mark tells no caller whether the mirror holds
  one. Each decision is judged once per read, and `decision.precedents` serves it from
  the record its admission read. It is served under the namespace's name with
  `access: "per_item"` (and, in `search.query`, the audience label `item_access`); a
  refused one answers as missing and is never counted, and a failed check admits none of
  the read's. The mirror is never named: a hit cites its governing item under the address
  the namespace serves the copy at, and no other document; its outcome quote, and its
  check flags with it, are kept only when said in that item, whose copy its admission
  checked, and a `search.query` hit names the quote's read in the namespace, through its
  per-item check; and it names no `memory.get` call, which reads no mirror. The mirror's
  search runs merged into the read, so it writes no trace or exposure row of its own,
  which would name the decisions it ranked that the caller may not read. A timeout
  while checking a candidate's owner or reviewers could also identify a match. The
  ranking keeps its warnings private and keeps a partial answer out of Loom's
  caches. When the vector search fails, both reads report `item_decisions_dropped`
  with the reason `vector_leg_empty`. The warning stays the same if a separate
  lookup finds a decision, including one that the reader cannot open. Checks on
  admitted records still report failures.
  The decisions served are credited no recall and recorded
  in no exposure row (see Counts below). The
  `search.query` fold runs beside the home search and reads the addressed namespace's
  mirror alone, on a first page. It takes the mirror's decisions whatever that search's
  own verdict, which weighs refused decisions too, and admitted decisions answer a
  section whose home search abstained on their own calibration. Either read that fails to
  fold them in serves its own answer alone and names `item_decisions_dropped` in
  `degraded`. A page of parked precedents serves none of them. A deployment decision
  stratum's precision sample draws them beside the namespace's own, from the mirror every
  read folds in (`decision_mirror.item_mirror`), and lists them under the same admission
  ([decision strata](../features/memory/decision-strata.md)); it admits them after each
  origin's share is taken, so a refused one shortens its origin, and a draw whose lists
  cannot be read is refused. One drawn counts in no stored figure of the stratum's
  report, only in a report's answer to a caller its item's list admits (see Counts
  below).
- **Writes drawn from them.** Each decision a read serves is noted as a read of its
  governing item (`request_work.note_served_item`), as a read of the item's copy is: on
  `decision.precedents` once the answer is cut to its `top_k` (`Admission.note_served`),
  on the `search.query` memory section for each decision the fold admits, and on the other
  reads for each decision their check admits (`decision_mirror.admit`), a list's or a
  timeline's before the answer is cut, as a search notes the copies it ranked. A links
  read resolves the decisions that assert its rows before its owner check drops some of
  them, and keeps rows its answer need not serve, so its check notes nothing: its answer
  notes each decision whose link it serves or counts by the item the decision's row
  carries (`item_links_read.ServedRow`, [links](links.md#resolution-and-visibility)). A
  later write of the reader is then attributed to that item (`labels.item_evidence`), so
  it is kept for its writer or stored for the readers every item's list admits, never for
  a reader of the namespace that list leaves out. The item alone is noted: noted as a
  namespace, the mirror would stand in place of the namespaces a `decision.precedents`
  answer names in the run's record (`run_reads.served_names`).
- **Run records.** A run is read by every viewer of the namespace, so its record names no
  per-item decision the namespace does not hold. `run.begin` and `run.complete` leave such
  a key out of the run's row, its report, its reflection and the audit row, whoever the
  caller is (`private_notes.split_keys`), and `run.get` and `run.list` serve none that a
  stored row holds unless the namespace holds a row at it that the caller reads. The coding
  plugins send no key served with `access: "per_item"` on a close: neither their stash of
  recalled keys nor their log of likely used ones keeps it (`runMayName`).
- **The other reads.** They check each decision through `decision_mirror.admit`, which
  plans the namespace's per-item reads (`source_access.prepare`) and admits a decision
  only while the copy of the item it governs from is admitted for the caller, and only for
  a caller's own read under no audience (`source_access.serves_copies`), as precedents and
  search do. The check itself marks nothing: the answer is marked as one that read a
  mirror (`request_work.mark_mirrored`, which drops the store parts of `Server-Timing` and
  flags an MCP answer `mirrored`) only once a decision is admitted. Every read made before
  that runs as private work (`diagnostics.private_work`), counted in no part of
  `Server-Timing`: the plan, the mirror's rows and records a list or timeline reads, the
  record a key is checked by, and for an id its collection and its row or key in the
  mirror. The collection's own statements still read more bytes where a refused decision
  passes their skip indexes. When a request finds a live mirror outside a private check,
  Loom omits the store parts of `Server-Timing` (`request_work.withhold_store_parts`).
  A private check alone cannot change which parts the caller sees. For `audit.list`,
  Loom omits them whenever the filters allow `memory.sensitive_read`, even on an empty
  page. This keeps the counts from disclosing a read the page cannot show. A lookup
  such as `memory.get_by_id` also omits them when it clears the row's namespace on a miss
  (`request_work.drop_row_namespace`). The request's ledger row leaves out the same
  figures (`event_args.request_work_columns`): no statement count, rows, bytes, time or
  refusal of its ClickHouse or Postgres statements and no wait for a pooled connection,
  since an admin of the namespace reads the row through `erasure.export`. So a refused or
  orphaned decision leaves the answer exactly as a key nobody holds leaves it. In place
  of those figures the row holds `store_parts_withheld = "true"`, and `cost.summary`
  counts the CPU of the request's statements, which carry its call tag alone, only for an
  org admin (`usage_measures.compute_sql`), since the org's viewers read compute. That the
  org admin still reads it is accepted: they own the org's bill, so their compute totals
  must add up to what the org spends, and a held call's CPU seconds tell them no more
  than the response time of their own call, the residual a held request already leaves.
  A request cut to an audience, a request of no per-item scope and a failed read admit
  none, and a list or timeline reads none of the mirror for the first two
  (`decision_mirror.read_leg` prepares the plan before it reads), so their answer is the
  same whatever the mirror holds. A failed read of the plan, or of its check, fails a
  list that folds (503), whose pages would skip what it did not read; a timeline then
  serves the collection's events alone and names `item_decisions_dropped` in `degraded`,
  and a list that only counts serves its page with no count in `applied`.
- **Words of the item alone.** A decision is served with the words of the item it governs
  from, the one document its check admitted the caller to, as a search hit is
  (`decision_mirror.said_in_item`): `memory.get` and `memory.get_by_id` serve its outcome
  quote and check flags only when the quote was read said in that item, and its proposed
  revision's source title, link, quotes and changed text only when the revision was
  stated there, else its origin and the fields it changes alone; a `decision.review_queue`
  row does the same, and serves its other quotes and its item's title, link and address
  only when its speaking edge quotes that item (`decision_trust.keep_item_words`);
  `memory.list` and `memory.timeline`, which read no quoted document, serve neither; and
  `memory.history` names a source's title, address, link, speaker and place in a
  recording only for a source in that item, every other source by its origin, said time
  and stance alone.
- **By key and by id.** A per-item key (its `~` and 16 hex) names a row of the collection
  only once a widening moved a kept decision there with its key and id
  ([path changes](#path-changes)), while its copy in the mirror waits for the move's purge,
  so the collection is read first. On a miss, `memory.get` checks the mirror for an
  admitted decision (`decision_mirror.by_key`). An empty `memory.history` page first
  looks up the live mirror (`decision_mirror.mirror_for_key`), without reading its rows.
  It then checks the collection for a revision the caller's labels admit, regardless of
  the period or page (`_holds_revision`). A retained revision keeps the page empty. Only
  when the collection has no such revision does history check the mirror's copy
  (`decision_mirror.admitted_item`). Admission marks the answer `mirrored` and notes
  the item as served. The history cursor is
  bound to the call as sent, so its next page reads the collection first too. A list names
  each row it serves by its store and id, so a page holding both copies of a moved decision
  serves the collection's with its label view.
  `memory.get` cites it only by a section of the item it governs from, at the address the
  namespace serves the item's copy at (`decision_mirror.served_citation`), as a search
  hit does. `memory.get_by_id` reads a head where `namespace_for_id` answers; for a mirror
  decision, which no grant reaches, it answers None, and
  `decision_mirror.collection_of_id` takes the id's holders that `namespace_for_id` read
  in the same request (`id_namespace.read_holders`, so they are read once), keeps the one
  mirror holding it whose collection's live mirror it is (`mirrors.home_of`), authorizes
  viewer on that collection as any holder of an id is reached
  (`id_namespace.one_reached_holder`, so a soft-deleted collection or an unverified grant
  refuses) and admits the row, else answers missing. `namespace_for_id` itself is
  unchanged, so an update or verify by id answers a mirror decision as missing; a review
  reads it as `memory.get_by_id` does
  ([reviewing per-item decisions](#reviewing-per-item-decisions)).
- **Sensitive reads.** The `memory.sensitive_read` row of a read of a `high` per-item
  decision by key, by id or through its history is filed under the collection, and its
  `row_labels` names the item it governs from by a keyed hash of its address, never the
  address (`audit_label.item_entry`, `decision_mirror.item_hmac`). `audit.list`,
  `erasure.export`, a namespace snapshot's audit tail and the audit chain of
  `memory.lineage` serve the row only to a caller the decision's own check admits now, on
  its own read under no audience, as the decision is read through the collection's live
  mirror, and only while the decision governs from that item
  (`decision_mirror.admitted_item_hmacs`, which reads the records of a page's decisions in
  a mirror together), so a viewer of the collection the item's list leaves out is served
  neither the row nor the decision's key or id, and a decision purged or moved out of the
  mirror serves it to nobody. A check that could not verify its answer serves the row to
  nobody and marks the answer the server's. Such a row takes no place on a page of
  `audit.list`: the page reads on past it, as the paging rule of
  [audit rows of labelled rows](labels.md#audit-rows-of-labelled-rows) says, and the
  answer is marked as one that read a mirror only when a row it serves names an item.
- **Access rows.** A read by key or through its history names the collection, so on a
  restricted collection the gate leaves the collection's `namespace.restricted_access` row
  whatever the read finds, and every viewer of the collection can list it: it names the
  op, the caller and the time, not the decision. A read or review by id reaches the
  collection only through the decision (`collection_of_id`), so the access rows it leaves
  there, the `namespace.restricted_access` row of a restricted collection and the
  `namespace.platform_access` row of each platform grant that admitted one of its checks
  there (the collection's viewer check, or the read plan of the item's check), carry the
  entry the call keeps for the collection (`request_work.note_access_item`), whatever it
  answers. Before the viewer check that is an entry no label scope admits
  (`audit_label.unread_entry`). Once the list of the item admits the caller it is the
  decision's key and the entry of its item, beside the decision's own label where the call
  read its head (`decision_mirror.note_admitted_item`), and the audit readers serve the
  rows as they serve the sensitive read's row above: only to a caller the decision's own
  check admits now, so a viewer the item's list leaves out lists neither the access nor
  who made it or when. A call the list refuses, and one that fails before the list admits
  its caller, leave their rows to no reader. A refused call answers as for an id no
  namespace holds, so it leaves no restricted-access row, but it keeps its platform
  grant's row, so the log still holds that the grant was used. A call the list admitted
  and then answers as for such an id (a lapsed row, or one the request's marks refuse)
  leaves no restricted-access row either, and its platform grant's row keeps the item's
  entry. A repeat answered from a stored answer that served a mirrored item leaves its
  rows under the entry no label scope admits, since the stored answer keeps no decision
  key to judge an item entry by.
- **Ledger rows.** The transport files the `loom.agent_events` row of such a call under
  the collection, whose every viewer reads the ledger's participation columns: who called,
  which op, when, how often. So the row carries the entry its access rows carry, as the
  JSON of those fields in its `row_labels` column (`event_source.ROW_LABELS`), and a marked
  row in `agent_events_private` keeps it. Every reader that serves those columns to a
  namespace viewer (`agents.connected`, `namespace.summary`, `memory.inspect`,
  `namespace.audit`, `policy.check`, `cost.summary`, `session.receipt`, the dashboard's
  sharing summary and the rest of the readers of `event_reads.MASKED_EVENTS`) serves the
  row only to a caller the audit readers would serve the access row to, judged as
  [ledger rows of labelled calls](labels.md#ledger-rows-of-labelled-calls) says. The
  history a policy rule counts still takes the row under the collection, and a user
  erasure rewrites the entry to one no reader is served.
- **Lists.** A list reads the collection's page, then at most twice its `limit` (1,000 at
  most) of the mirror's decisions that match the same filters, from the position its
  `mirror_cursor` carries, admits them in one batch and merges them newest first, the
  collection's row first on a tie, before the limit. Only decisions are read, so no other
  row of the mirror takes a place. A read of them that came back full and holds one the
  caller is admitted to bounds the page: no collection row older than the last one read
  is served, so the page can be short with `truncated` set, and the next page continues
  both reads, from `offset` plus `rows_read` and the answer's `next_mirror_cursor`. A read
  of refused decisions alone sets no bound and no `truncated`, and a refused decision left
  unread sets no `truncated` either, so a caller admitted to none gets, at every `limit`,
  the page of a collection without them. A page that takes every decision of such a full
  read, or that would end the list short of it, reads on past it before it is served, so
  an admitted decision behind it places on this page or sets `truncated` for a later one,
  three times as many again each time and at
  least 64, under the same plan (`decision_mirror.reads_on`, `read_on`), until a read
  holds an admitted decision, the decisions end or the page has read 1,000 of them, which
  takes three reads on at most. The position counts the
  mirror rows read, refused ones included, so it travels sealed
  (`secrets_at_rest.seal_handle`, at a fixed width) under a MAC bound to the caller and
  every field of the request that chooses rows: no answer states how many decisions the
  caller is refused, and a cursor sent under other filters, where it would tell how many
  they matched, is refused. A caller's own
  offset pager without `mirror_cursor` folds none, so its offsets keep meaning the
  collection's rows, and its answer names `mirror_cursor` in `applied` (reason
  `per_item_not_folded`) in a collection with a mirror. A list without `include_per_item`
  reads the same bounded leg and counts the admitted rows in `applied` as left out. A
  row whose item's copy is past its source's recheck age, with no live answer from that
  source, is neither admitted nor refused, so the entry then names no count
  (`left_out: null`), as after a failed read. The two reads run side by side. The
  collection's live mirror comes from the lookup the other single-namespace reads share,
  kept per process for 10 seconds (`decision_mirror.item_mirror`), since most collections
  have none and every list asks; a mirror this process registers drops the entry.
  Admission still binds only the live mirror the request's plan reads afresh, as for
  precedents and search.
- **The bound a full read sets.** Admission is decided per item after the read, so the
  bounded read holds refused decisions too, and only an admitted one turns a full read
  into a bound. Two trade-offs follow from keeping each page's reads bounded. A caller
  admitted to a decision among a full read learns from the short page that at least
  twice the page's `limit` of per-item decisions match its filters ahead of the
  collection's next row, and by varying `limit` how many refused ones match ahead of the
  one it reads, up to 1,000; no key or text of them. And a full read of refused ones
  sets no bound, so a page that took all of it, or that would end the list short of it,
  reads on, at least quadrupling the read, to find whether an admitted decision places on
  the page or follows it: at most 1,000 decisions a
  page, read in three reads on at most, each a mirror read, a records read and one
  admission check, whose count no answer states. An admitted decision behind more
  refused ones than that comes on a later page after collection rows older than it, or
  on none once the collection's rows end first; a narrower filter reaches it. Removing
  that would take reading the mirror on until the page fills, a scan of every refused
  decision for each page, or an admission decided in the statement, which no predicate
  over the stored row can make. A caller whose plan binds no source reads no leg.
  `memory.timeline` has no pages, so it takes no bound: it merges the admitted rows of
  the first twice its `top_k` (1,000 at most) matching mirror decisions, read with no
  total, into the collection's events and adds them to `total_matching`, and never
  leaves a collection event out for them, so a caller admitted to none answers as for a
  collection without them. An admitted decision past that read is not served, and a
  narrower `since` or `until` reaches it; whether it is served tells a caller admitted
  to it how many refused decisions match ahead of it, up to the read's size, as a
  list's bound does.
- **Links.** `knowledge.get`'s `decided_in` ends that name a mirror decision are shown
  under the collection at its address there (`decision:<collection>/<key>`) with
  `access: per_item`, never the mirror's; a walk reads the decision's own links at its
  stored address. `memory.chain` reaches such an end under the collection too. Its
  decision leg reads an end's rows in the namespace its node names, the collection,
  which holds no row of a decision kept in its mirror unless a widening has moved the
  decision there, so the handler drops the end and its link; a moved decision is the
  collection's own row and is shown as one. The walk still gives the end a place, its
  room or a count on a cut side, so the chain notes the item it governs from as read. A
  chain does not walk past such a decision.
- **The request ledger.** A per-item key carries its list origin's digest, and a call's
  row in `loom.agent_events` is read by every reader of the collection it is filed in,
  admitted to the item or not. So the row of a call whose arguments, at any depth, the
  answer fields the row copies or its error message hold a per-item key, alone or within
  a text, keeps no argument of the call, as the row of a call that touched a labelled row
  keeps none (`decision_schema.names_item_key`, `_common.ledger_withholds_arguments`). A
  text holds the key in a decision's address (`decision:<collection>/decision%3A…`, by
  which a links graph names a per-item decision and its `cut.next` sends it as
  `source_uri`), in a citation (`memory:<collection>/<key>`) or in a sentence. The row's
  `memory_key` is empty, its `args` hold no argument entry, digest, answer field or error
  message, and they say `args_withheld = "true"`, so a history policy leaf that compares
  arguments counts the row as a call it may ask about
  ([the request ledger of labelled rows](labels.md#the-request-ledger-of-labelled-rows)).
  The answer fields a row copies are the strings of its top-level identifier fields, such
  as `memory_key` and `source_uri`, a list's among them, and a numeric map's keys
  (`event_args.result_identifier_texts`), and an answer the check cannot read withholds
  the arguments. A key elsewhere in the answer, such as among the keys a `memory.ask`
  answer cites, leaves the row a count at most and withholds nothing.
  The key's form decides, so a served call, a refused one and a call of a kept decision a
  widening moved into the collection with its key are filed alike, over HTTP and MCP.
- **Counts.** No figure counts a per-item decision for a reader of the namespace its
  item's list leaves out, an admin included, except a decision stratum task's counts of
  its drawn items: each origin's `precision_drawn`, `claimed` and `short`, and
  `hidden_items` on a page of its items, reflect the per-item decisions the lists
  admitted its drawer to, for every admin of the namespace. They state the sample as the
  drawer's reads served it, as they do for a decision whose record the drawer's label
  reads and another admin's does not; no key, text or id of such a decision is shown to
  an admin its list refuses. Its `precision_reviewed` counts a review as the caller reads
  it: a review of a decision the mirror stores is read, as private work, only for a
  caller the list of the item it governs from admits (and, for an item drawn from a
  per-item copy, that copy's list too), and counts for no one else, as a review of a
  decision of the namespace whose row an admin's label leaves out counts for no such
  admin. No read names one it serves in an exposure
  row (`memory.get`, `memory.list`, `decision.precedents`, `search.query`): the call files
  its row of the other keys it served, so `memory.exposure_summary` and a
  `breadth_within` leaf, `policy.check`'s included, count none. A call that serves one is
  marked as one that read a mirror, and a breadth rule reads it as it reads every marked
  call, as history it cannot count: an enforcing rule refuses while one is in its window.
  A decision stratum report stores figures that count no per-item decision or per-item
  item (one drawn from a mirror's document), and no item or decision whose row carries a
  label (`audit_label.label_of`), so `get`, the gauge and the alert read the same figures
  for every admin, whoever reports. Its answer adds, for its caller alone, the items and
  decisions that carry a label the caller's label admits, the
  per-item items whose copy the caller's list admits now (`decision_mirror.counted_copies`)
  and the per-item decisions of the namespace's one live mirror that quote them and that
  their item's list admits the caller to (`decision_sample.per_item_on_items`, through
  `decision_mirror.counted_records`), both checked under one read plan prepared once
  (`decision_mirror.counting_plan`), and says in `caller_counted` how many of them enter
  a figure. Those checks serve and mark nothing, and every read of the mirror they make
  is private work: the edges in a statement of their own, then, once, the records the
  check and the people fields read. A check whose read failed refuses the report (503)
  before it stores anything. A copy past its source's recheck age with no live answer
  from that source (`ReadPlan.confirm` withholds it as `recheck_unavailable`) is neither
  counted nor refused: the answer leaves out the per-item items drawn from it, the
  sampled decisions governed from it and the items quoted by a per-item decision
  governed from it, whose gold reads neither as found nor as missed, and counts in
  `caller_unchecked` those a figure might count; progress counts in `precision_unread`
  the decisions whose review it left unread for that reason and on which no review it
  read stands. No progress count tells whether a per-item item's document was removed:
  `left` counts the namespace's own items alone
  ([decision strata](../features/memory/decision-strata.md#per-item-items)).
  Once a switch to collection-wide is stored, no list admits the source's per-item copies,
  so no answer counts them or the decisions that quote them. A report whose checks
  admitted a copy before the switch was stored can read a decision the move holds in both
  stores ([path changes](#path-changes)); it counts at most once, as the namespace's: the
  answer adds no per-item decision that the caller's read of the namespace keeps under its
  key and memory id (`decision_sample.not_held`), and for a caller whose read hides the
  namespace's copy, the mirror's copy counts.
- **Item gone.** When the item a decision governs from leaves every read (its head in the
  mirror is deleted, a worker's copy included), the cascade hands the decision to the
  newest live item of its lineage with the same list origin, by said time, and rewrites
  the active record's `origin_item` in place under the decision's review lease, a
  tombstoned row's included, never waited for (`decision_governing.reassign`), after the
  batch's audit rows: no new version, no memory row written. Each handoff that lands
  leaves a hash-only `decision.cascade` row (`handed_off`, or `orphaned` with no item
  left) naming the old and new item by their addresses' SHA-256. A key whose lease is held
  is left for the next pass. With none left, `origin_item` is emptied and the decision is
  orphaned: no reader is admitted to it, and its collection's admins may delete it
  ([the orphaned purge](#the-orphaned-purge)). A later version carries `origin_item`
  forward.
- **Rolling window.** A per-item source whose copies a rolling window bounds mines nothing
  (`mining.refusal`, `mining.window_refuses`). The decisions it mined into the mirror
  before the window applied, while an org admin's terms attestation held, say, are
  stamped `rolling_expired` by the governance pass's rolling leg, as a rolling source's
  decisions in its namespace are: the leg reads the mirror's edges of the source's name
  whose address ends in its id, and the cascade decides each by the rules of
  [terms causes](#terms-causes), which purge it rather than hand it to another item
  ([rolling sources](source-governance.md#rolling-sources)).
- **Chat notices.** A per-item chat source's channels are held to the notice its
  members were told as any chat source's are: its notice names mining by the switch in
  its controls, and turning that switch on holds each read channel told a notice without
  it unmined until an admin confirms the new notice there
  ([document sources](document-sources.md#the-mining-notice)).
- **Rollout.** Mining a per-item document, turning a per-item source's mining on, a
  disambiguated key and the reads all wait for every live server to run migration 519
  (rule 1059); before then a per-item document waits as `waiting/rollout`.

## Path changes

A worker source's switch from per item to collection-wide (`knowledge.source.worker_assign`
with `access: namespace` on a mirrored source) moves its copies from the namespace's
mirror into the namespace, and the decisions mined from them follow
(`decision_moves.widen`). Every stored assignment of a collection-wide source whose
namespace has a mirror runs it, so the widening moves them and a later assignment moves
what an earlier one left.

- **Which decisions.** A decision of the mirror counts when it holds a live or kept own
  edge and every one of them comes from the source's documents there: one another source
  also supports stays where it is. In the mirror a document is its source's by the
  source's id, which ends its address (`mirror_uri_suffix`), never by its name, so the
  decisions of an earlier source of the same name, removed before this one was assigned,
  stay where they are. Each is judged by the frozen rule (`decision_frozen_reason`): one
  a person confirmed, pinned or edited, one whose outcome is recorded, and one whose
  author was not read move; the others retire. A decision that moves needs one of those
  documents to have a copy now: live in the mirror, or at the address the switch sends it
  to in the namespace (its mirror address without the source's suffix). One whose items
  all left before the switch neither moves nor retires: no reader is admitted to it in
  the mirror, and the switch, which carries none of its items to the namespace, must not
  open it to every reader there. While the switch still sends the copies (the retirement
  of the mirror's copies is queued, or the worker has not completed the full listing the
  switch asks for), one with a copy in neither place may be one whose mirror copy the
  retirement removed before its namespace copy arrived: it is named `later`, so the
  assignment answers `decisions_left`, and an assignment made once the copies arrived
  moves it, or leaves it out when its items left.
- **Retire.** Under the decision's review lease, read again there, its live own edges are
  dropped and its row withdrawn at the version read (`memory.delete_version` with
  `withdraw_version`, so no refusal is recorded), then its pending proposals are
  superseded. A delete that does not tombstone the row, or raises while the row is still
  served, writes the edges back. A decision found no longer served, or supported by
  another source too, is left where it is and not named. The full turn the switch asks
  for sends every document to the namespace, whose mining states the decision again
  under the namespace's key.
- **Move.** A move is refused (`refused`) while the namespace holds another decision at
  the key, or the namespace's blacklist refuses the decision's active record
  (`check_version_blacklist`). Otherwise it holds the decision's review lease from its
  first copy through the purge of the mirror (a widening takes the leases of up to 32
  keys together, `MOVES_A_PURGE`, in memory id order, waiting a second for each and none
  past its budget: a key whose lease another call holds is `busy`, one not tried in time
  `later`), and judges the decision again there by the rule above: one placed onto by
  another source's item, deleted by a person, no longer frozen or left with no copy of
  its items since the widening's read stays in the mirror, where the cascade judges it as
  the mirror's copies retire, and is not named, unless the switch still sends the copies:
  one left with no copy then is named `later`. While the namespace holds no head of the
  key but still rows a stopped move copied there, as a removal left unconfirmed leaves
  them under either storage mode, the move first removes that copy with the stamp the
  earlier move stored (Copies left behind, below), and while it is left the key is `busy`
  with nothing copied: the version copy would take that history for copied.
  Otherwise it writes the target first: every memory version as stored, with its memory
  id, key, version, trace and expiry reason, through `inserts.insert_memory_versions`, one
  at a time; the search documents and a long value's chunks through the paths that write
  their index copies; the proposals, their record JSON restamped as the records' are; the
  review records, lexical statistics, reinforcement row, pending re-derivations and
  reference rows; the edges but the `deleted` ones, with `scope` emptied and
  `doc_namespace` kept; and last every
  extractor record of the key with its record id, status, validity and field rows, the
  record's `scope` and `origin_item` emptied (`records.copy_records`; under the Postgres
  authority the key's record lock is taken in both namespaces, the head copied as the
  target's head and the copies sent through a held `record.publish` job). The records'
  checks run before anything is written (`records.check_copy`): another active record at
  the key refuses the move, and a key a job still owes ClickHouse a record row of waits,
  as one whose history holds a version the authority has not published yet does before its
  first version is written. The records go last so that a move stopped partway holds none
  at the target: an older build takes records that state a part's versions at their times
  for its own copy of that part (rolling-upgrade rule 1124). Each keyed copy is an
  `INSERT ... SELECT` that reads its rows in an inner query and is counted first: one that
  writes fewer rows than the count stops the move (`failed`) before the edges. Then
  the lineage link set is sent under the decision's owner in the namespace, with the
  scope links it held. Only for a key whose set was sent (else `busy`) the decision purge
  removes every row of the key from the mirror with cause `moved`, under the mirror's
  derived shadow too but a served row there a person or a process stands behind
  ([the decision purge](#the-decision-purge)), which also erases the links the mirror's
  owner held. A decision's address names the namespace that stores it,
  so it changes from `decision:<mirror>/<key>` to `decision:<namespace>/<key>`: the purge
  sends the set of each decision linking to the mirror address once, that link naming the
  namespace address by the same relation (`purge_keys`'s `moved_to`), under the review
  lease the move holds when it is one of its own and under one it takes otherwise. So a
  link between two decisions of one source holds whether the other one moves with it, in
  a later purge or assignment, or stays in the mirror: one that moves later carries the
  namespace address with it, and its own purge names it in the namespace in the set of
  the one that moved first. The purge's names are pruned and its deletes run only while
  the mirror's head stands at the newest version the copy read, checked before the prune
  and again inside the fence that holds the key's writes back: a pin or an outcome, which
  take no review lease, written since the copy leaves the key `busy`. Filing a change
  request takes no review lease either, and the purge takes every request of the
  decision's memory ids. The move draws a version stamp before its copy, once no request
  of the mirror at or below it can still land (`decision_purge.request_stamp`): inside the
  fence a forget takes over the mirror, which takes every stripe a request's write holds
  from the version it draws until its insert lands, and under the Postgres authority,
  where a request is a content send that takes no fence, before it reads and waits out the
  mirror's content sends, each of which commits its delivery row before its request draws
  a version. A busy fence or a send still in flight leaves the key `busy` with nothing
  copied. The purge's ClickHouse deletes run only while the namespace holds, at a version
  as new, each of the mirror's requests written since the stamp
  (`change_requests.not_held_in`), read last before them: inside the fence, which holds a
  request's write back, and under the Postgres authority once the wait for the namespace's
  content sends let those in flight land; a wait that ends with one still on its way runs
  neither, for the next call to wait and check again. A request filed since the copy stops
  the purge (`decision_purge.AsksLeft`); the move copies the key's requests written since
  the stamp into the namespace, each labelled ask's label recorded there first, and purges
  again. A `closed` decision, which a reader of the mirror's open changes writes once the
  memory settled the change or is gone, is the mirror's verdict against its own head: it is
  neither counted nor copied, and the namespace reaches its own. The move copies the
  mirror's requests at or below the stamp alone, each of which landed before
  `request_stamp` returned, and a carry draws its own stamp the same way, copies the
  requests above the key's stamp and at or below its own, and raises the key's stamp to
  its own once the copy landed. So a request at or below a stamp was in the mirror for the
  copy that stamp bounds, and the namespace lacks it only where a redaction there, which
  takes no lease either, deleted it since: the move does not bring it back. A request
  versioned above a copy's stamp is in no copy, and the purge's check carries it. A raise
  bounds the checks of the mirror's requests alone, and the removal of a copy checks the
  namespace's from the move's own stamp (below). The move keeps its stamp in the control
  state (`loom.control_state`, key `decision_move_stamp:<org>/<memory id>`, holding the
  mirror's name, the stamp and each store's raise) from before its copy until the purge is
  confirmed, the copy is removed or the key is found `gone`, and raises and deletes only
  the stamp it stored; the org's deletion deletes any left, under the Postgres authority
  in the ClickHouse control state too ([deleting an org](cells.md#deleting-an-org)), and
  the removal that ends the org's move to another cell deletes them there
  ([removal](cells.md#removal)). A key whose stamp is not stored is `busy` with nothing
  copied. One the move cannot copy a request for is left `purging`, the mirror's rows and
  the copy in place. Under ClickHouse alone nothing of the mirror was deleted, and the
  next assignment moves the key again, as it does under either storage mode where the
  purge's fence stayed busy through its wait. That move finds the copy the earlier one
  landed (the namespace holds its edges, its head under the mirror's memory id, and its
  records, or none because a redaction there took each with its version: **Repeats**,
  below) and keeps the earlier move's stored stamp: it copies the mirror's requests above
  that stamp alone, as a carry does, and then raises it, so a request a redaction of the
  copy deleted in the namespace is not brought back. Its other copies leave out what such
  a redaction removed by the versions it scrubbed, whatever the stamp (**Repeats**). It
  keeps the stamp stored until its purge is confirmed, a move that stops before writing
  included, since the copy still serves, and a move that cannot read the stored stamp
  copies nothing (`busy`) rather than store its own over it. A request a stopped move's
  removal carried back to the mirror, which a redaction of the copy then deleted in the
  namespace while the removal's fence stayed busy, lies above the kept stamp and comes
  back with that move: nothing in the rows tells it from an ask filed at the mirror.
  Under the Postgres authority the mirror's head went before the check, and the next
  assignment finishes the purge with the stored stamp: it copies the requests written
  since, purges and deletes the stamp. A purge finished with no stamp stored (the move ran
  on an older build, the deployment moved to the Postgres authority since, whose copy
  takes no control state, the org moved to another cell since, whose move copies no stamp,
  or a move of the decision the other way stored its own stamp over it) cannot tell a
  request filed after the copy from one a redaction deleted in the namespace, so it checks
  every request and copies none. A key whose request the namespace lacks then stays
  `purging`, the mirror's rows kept, that request among them, and the copy serving in the
  namespace. Each widening names it `decisions_left` in its `degraded` and its key in the
  log line `decisions left in the mirror`, and assigning the source again does not clear
  it: it clears once the namespace holds each such request at a version as new, as when
  the same agent session asks for the change again there, or once an erasure takes the
  request from the mirror. An ask or a person's decision on a change reads the memory's
  head again once its write holds its place, its stripe of the fence or, under the
  Postgres authority, its committed content delivery row, answers 404 when the head is
  gone, and draws its version then (`change_requests.suggest`): the purge deletes the
  heads inside the fence, and under the Postgres authority before its wait for the content
  sends, so none lands in the mirror once they are gone. The purge is called again while
  its mutations run, for up to 30 seconds or the rest of the widening's budget (else
  `purging`). A confirmed move leaves one hash-only `decision.version` audit row in the
  namespace (action `moved`), which carries the label of the decision as the move read it:
  the move copies the label columns, and a decision a narrowing carried into the mirror
  keeps its removal entries. A key left is named `decisions_left` in the assignment's
  `degraded`.
- **Copies left behind.** A move that stops after its copy began and before the mirror's
  deletes ran removes, under the same leases, what it copied: the decision purge of the
  namespace's rows of the key that carry a memory id or record id the mirror's rows of the
  key hold, which no other decision's rows do, or a live or kept edge under a memory id
  the mirror's key held, which a removal whose rows went leaves until its edges are
  written `deleted`. A head in the namespace is the copy's only under a memory id the
  mirror's key held, the decision's or an earlier incarnation's, at a version the mirror
  holds of the key: a copy keeps both and every other write draws them afresh, and the two
  stores' stamps say nothing of which write came last. Any other head is a write made
  there since the copy, which keeps its rows; where it finds only the copy's edges, the
  removal writes those `deleted` and purges nothing, since the purge would take that write's
  rows. A change request an agent filed in the namespace on the copy since the move's stamp,
  whose head serves it there, is carried back to the mirror, where the decision stays,
  before the removal's deletes run, as the mirror's purge carries one the other way, and
  raises the namespace's stamp as that carry raises the mirror's. This check counts from the
  move's own stamp, drawn before the copy, whatever a carry out of the mirror raised the
  mirror's to, so an ask filed on the copy below that raise is carried too. Requests from
  the mirror above that stamp can reach the copy as well: under ClickHouse alone a carry out
  of the mirror brings them (a write at the mirror after it landed leaves the key `busy` and
  stops the move), and under either storage mode so does a repeat move over a landed copy,
  which copies the mirror's requests above the stamp it kept and raises the mirror's alone.
  One that a redaction in the mirror deleted before the removal is counted by this check,
  and nothing in the rows tells it from an ask filed on the copy. So the removal carries
  nothing back where the mirror's key holds a version a redaction stamped, under either of
  its names and at any time, or where that read fails: a version's `redacted_at` is when its
  redaction began, before it deleted the key's change requests, so no stored time tells when
  a request went. The version an `anonymize` expiry writes, which deletes no request, counts
  only once a redaction scrubbed it. The removal then counts none of the copy's requests and
  removes the copy with all of them, an ask an agent filed or a decision a person recorded
  on the copy since the stamp included, which is lost, as a removal on a build that carries
  none takes it. A move's own redaction of a kept row's history under the mirror's shadow
  counts as such a version too. The move's stamp stays stored while its copy is left, and
  the removal a later widening makes carries with the stamp; with none stored that removal
  carries none, and a copy holding a request the mirror lacks is left there, as is that
  request. A removal left unconfirmed can leave the copy's rows with no head in the
  namespace under either storage mode: its delete of the copy's history still runs once the
  head's ran, or, under the Postgres authority, it stopped at a request it could not carry
  back or a content send still on its way once the authority's deletes ran. A widening moves
  a key a person stands behind rather than removing its copy, so the next move of the key,
  which finds those rows and no head in the namespace, removes that copy first with the
  stored stamp, carrying a request filed on it back, and stores its own stamp only once the
  copy is gone; while it is left the key is `busy` with nothing copied
  (`decision_moves._finish_removals`).
  A key that holds other decisions' history, records or edges with no row of
  theirs is purged whole instead (`decision_moves.purge_left`), with what the decision's
  own earlier move left there, and only while it holds no head but the copy that move
  made: under the review lease of every memory id the key's versions and edges carry, so a
  removal of theirs that runs keeps the key; the rows those ids name in every table a
  delete by id takes go too, all but those of an id a row of the namespace at another key
  holds, or under Postgres a head the authority holds there, whose decision keeps them. An
  id whose head stands at the purged key, the copy the decision's own move made, goes with
  the key whatever another key holds of it, in both storage modes, and under Postgres its
  delete by (namespace, id) takes its head at every key: the narrowing removes every key
  holding the decision's rows together (below), so no move goes on at one of them
  meanwhile. A change request filed on that copy since the stamp its move stored, under a
  memory id the decision's key holds where it stays, is carried there first, at that key,
  as a removal carries one; only those ids are checked, and the requests of the other
  decisions' ids go with the key. With no stamp stored none is carried, and the key stays
  `busy` while that store lacks such a request, the request in place. Where the collection
  key holds a redacted version, or that read fails, nothing is carried back and the key
  goes with every request on it, as a removal's copy does (`decision_moves._redacted`):
  the carry raises the stamp's raise for the mirror above every version, so the decision's
  other keys there carry none either. A failed read's raise is stored too, so a key left
  `busy` for a later run carries none either. The narrowing reads the stamp once before it
  clears any key of the decision and passes it to each such purge and to its removal of
  the decision's own copy at another key (`decision_moves.remove_moved`), which carries
  with it and leaves it stored. Each checks and carries the requests of every memory id of
  the decision, whichever its key holds: a carry raises the stamp's raise for the mirror
  to the stamp it draws before its copy, which then stands for each id a later key's check
  of the mirror counts from it. It deletes the stamp, as their carries raised it, only
  once every key is clear, so a key left `busy` finds it at a later run. The purge is
  confirmed only once none is left; each link another decision holds to the key is
  dropped, and the key stays `busy` while one still names it or its holders cannot be
  read, since the decision moved there next would be named by it. Such leftovers are no
  live decision's: a removal not confirmed leaves them, so does a memory retention window,
  which deletes a key's rows and versions but no record or edge, and so does an edge a
  document's new copy repointed after a removal confirmed. A decision's records with no
  version beside them are no write still running, though a decision's record names no
  memory id whose lease would hold it: a move writes a decision's records last, after its
  versions, and every other writer of the mirror writes a decision's row before its
  record. A copy stopped partway, whose newest row is an earlier incarnation's since the
  versions copy oldest first, is the copy's, removed, and a repeat of the move goes on
  over it. A link another decision holds to the copy names the decision at its mirror
  address again, where it stays. The removal is purged again while it is not confirmed, as
  the mirror's purge is. A widening also looks for such a copy of a decision that stays in
  the mirror (one about to retire, one a person deleted, one another source also supports,
  one whose items all left) and removes it under the decision's review lease, so no copy a
  move is still writing is taken for one. A decision whose copy is not removed by the end
  of the widening (its removal unconfirmed, or its lease busy) does not retire yet, since
  the retire drops the edges by which the next widening finds the copy, and is named
  `purging`. A key with no row in the mirror whose namespace edges have no head beside
  them is such a removal, finished there, never a landed move; one whose head there is
  under another memory id than those edges' is a write made there since, which keeps the
  key: the decision's edges there alone are written `deleted`, and the move is `gone`
  (`purging` while one rewritten since its read is left).
- **Budget.** A widening starts retires and moves for 20 seconds (`SWITCH_BUDGET_S`) and
  names the rest `later` in its `left`, so an assignment's call does not wait for every
  decision of a large source; the next assignment moves them.
- **Repeats.** A repeat while the mirror's head stands runs every copy again. A memory
  version the namespace holds is not copied again, a record only when the mirror wrote it
  since its copy, and a review record only where the namespace holds none of its id; the
  other copies land on the rows they wrote, as their tables keep one row a key and version
  or drop an insert of a block they hold. A redaction of a copy in the namespace takes no
  lease: it scrubs the version it names and the later ones that copy its text, each
  keeping its content hash, deletes the records of those versions (paired with them by
  `redaction_lineage.records_of_versions`), the proposals built on those records, the
  search documents and chunks not holding the live head's text and every change request of
  the key, and blanks in place, at the link's version, the suggestion of each code link
  not made from the live head's value, while the mirror still holds them all. So every
  move that finds a head in the namespace, a first one or a repeat, reads the versions it
  holds at the key before it copies (`_target_redacted`), and where one is scrubbed writes
  back nothing that redaction removed: not the records of the scrubbed versions or the
  proposals built on them; no search document but a fence, which holds no text, and one
  whose content hash, that of the version it was embedded from, is the live head's once
  the copy lands (one with no real hash is not copied); no chunk but one the namespace
  holds at the same index and text, whose state the mirror's takes, and a live one of the
  mirror head's value (`set_chunks` identities) where that value is the live head's once
  the copy lands, since a chunk names no version; and a code link's suggestion and judged
  hash only where its `inputs_hash`, the value it was made from, is one the namespace's
  links hold a suggestion from (`suggested_inputs`, at most `SUGGESTED_MAX` values: past
  it the suggestions made from the rest are blanked too), every other link copied with
  both blanked, as the redaction left them. A record is paired with its version as the
  redaction paired its copy, against the versions the namespace holds: a copy writes every
  record at one version drawn after the versions it copies (`records.copy_records`), so a
  record is paired at the newest version the namespace holds of the mirror's, and not at
  its stamp in the mirror, where a later version repeating its text, such as a pin, would
  pair it otherwise. A record written with a memory version is stamped after it, so one
  the mirror stamped below the first version it holds above that newest one (with the
  journal's under the Postgres authority), or at any stamp where it holds none above, was
  there for the earlier copy; one stamped at or above that version was written since, and
  is copied. A record with no version of its own, a history record, may have been written
  at any time: one the namespace's versions pair with none, as for another text than
  theirs, no redaction there takes, and it is copied. A record the namespace still holds
  where a purge of records deletes it first is one no purge of records there has reached
  yet, so it is never left out: the mirror's later state of it, such as an erasure's
  rewrite, is copied over it. That is its row in the records table, and under the Postgres
  authority, whose purge first deletes the heads of the records it takes and the rows
  pending sends carry, also a head or such a row, while an active record counts only while
  it is the key's head. One a purge that stopped partway left only in the stores it
  deletes later goes as the pairing names it, so one the redaction took is still left out.
  A record an erasure scrubbed states no text, so one the namespace no longer holds is
  paired by its stamp, at the newest version up to the namespace's newest of the mirror's
  that holds the text of the version its own stamp falls on (the newest the namespace
  holds at or before it): it goes with that version or a later one repeating its text,
  such as a pin. A redaction that runs after that read, while the move copies, is not
  seen: the rows it deletes may be written again. Nor is one there between its scrub and
  its purge of records, or whose purge stopped after its Postgres step: its records still
  read as held, so the move writes the mirror's state of them over them, a tombstone too
  (under the Postgres authority then the key's head), and the proposals built on them,
  which a rerun of the redaction removes again. Nor does the pairing count a version
  written in the namespace while a copy ran, between its versions and its records; a
  version written there after its redaction ran, which, repeating a taken record's text
  after another text, pairs that record with a version no redaction scrubbed, so it is
  written again; or a record's own copy stamp once a later repeat copied versions the
  mirror wrote since that copy: the record is paired at the newest of those, so one a
  redaction took with an earlier version of a text a later version repeats may be written
  again. Nor can it tell a record an erasure scrubbed that has no version of its own from
  a version's record: a history record the earlier copy never wrote, as where that copy
  stopped before its records or the mirror wrote it since, before any version it wrote
  since that copy, is paired as a version's record, so it may be left out, and the
  mirror's purge then deletes its one copy, which states no text. Here the move deletes
  what no writer asked it to, by choice: no text tells such a stub from a version's erased
  record a redaction in the namespace took, and writing that one back would restore a
  record the redaction removed, while leaving the stub out loses only a record with no
  text. Everything else the mirror wrote is copied, whenever it wrote it.
  The change requests alone count from a stamp (above): a redaction deletes every one, on
  any version, so no version tells them apart. Only a key whose mirror row is gone is
  recognised by its edges, copied after every row in one statement, and its records,
  copied last: a namespace that holds a live or kept edge of the key under a memory id the
  mirror's edges of the key name, its head under one of those ids, and records holds the
  whole copy, so the key is only purged from the mirror again; so does one with no record
  when the mirror's key holds no record in any version and none of the copy's edges, in
  any state, names one (`record_ids`), as for a decision with none, whose move copies
  none, and one that holds no record while a redaction there took each record it would
  hold (`_records_redacted`): the mirror's key holds a record the earlier copy could have
  written that the namespace's versions pair with, and each of those belongs to a version
  the namespace holds scrubbed, or the mirror's key holds none, as a purge that deleted
  its records but was not confirmed leaves it, and for each text of the versions the
  namespace holds up to the newest of the mirror's (every version where none of the
  mirror's is left), the newest version holding it, which a copy's record stating that
  text pairs with, is scrubbed and comes before the live head's run of copies. Any other
  with that head and edges and no record, while the mirror's key still holds a record or,
  where it holds none, one of its edges names one, is a move stopped before its records
  whose source went since by another hand (its own purge runs only once the records
  landed): it is removed at the head's version, and the key is `purging` until that is
  confirmed. Such a removal, and one of edges with no head beside them, checks and carries
  no change request: once another writer took the mirror's rows no store holds the
  decision, so a request filed on the copy goes with that last copy, as the decision purge
  takes the mirror's requests with its rows. An edge names records only once a placement
  pins it, so a decision no other document was placed onto, such as one only the document
  it was mined from states, has edges that name none: its copy stopped before its records,
  whose source's records a purge took with its rows, reads as one of a decision with none
  and is kept, by choice, since a copy is deleted only where the stores show what it
  lacks.
- **What each table becomes.** `decision_moves.MOVE_TABLES` classes every table the
  decision purge deletes from as `copied`, `rederived` (the vector and chunk index copies,
  written with the copied rows) or `dropped` (caches, conflict rows, the Postgres follower
  rows the target's own writes make, and the graph rows of the mirror's entities, which
  the decision's next write builds again; the moved rows keep their entity names);
  `tests/unit/test_decision_move_tables.py` fails for a table the purge gains until it is
  classed.
- **Preview.** `knowledge.source.worker_assign_preview` answers
  `decisions: {move, retire}` on either switch, outside `preview_sha256`: mining changes
  the counts while a preview is open. They are judged by the same rule from the live and
  kept edges from the source's documents where they live now and their copies there
  (`decision_moves.dry_run`); a narrowing's come from `decision_narrowing.preview`, whose
  `retire` also counts the unreviewed decisions another source supports that it retires,
  and which lists the kept decisions with a version that moves or is stated again
  ([narrowing a source](#narrowing-a-source)).
- **Rollout.** Nothing moves before every live server runs migration 519 (rule 1059):
  before then no decision is mined into a mirror.

## Narrowing a source

The opposite switch (`knowledge.source.worker_assign` with `access: mirrored` on a source
every reader of the collection reads) sends the source's documents to the collection's
mirror, and the decisions mined from them follow (`decision_narrowing.narrow`, run as the
sync worker once the switch is stored; the mirror is made first when the collection has
none). A decision a person stands behind may also rest on other sources, which every
reader still reads, so it is split by version rather than moved whole.

- **Which decisions.** The source's unreviewed decisions retire as on a widening: the
  mirror mines them again from the copies. So does an unreviewed decision another source
  supports too that holds words only the source's documents gave
  (`decision_moves.retire_shared`): a version no other source supports, one a document
  of the source wrote that the other source keeps live, or versions that read none, when
  which of them came from the source is not known. Left in the collection, those words
  would stay readable to every reader of it. Once it is withdrawn, the other source's
  documents whose live edges it dropped are asked to be mined again at their revision
  (`decision_moves.mine_again`, through the mining row's compare keys), so they state
  the decision again from their own words; each is a whole mining billed to its source's
  budget. An ask not sent leaves the decision to come back at that document's next
  change, and the run counts that document (`Narrowed.unasked`): no later run finds it,
  since its edges left with the decision, so the switch's own run names the count
  `documents_unasked` in the answer's `degraded`, and a retirement pass adds it to its
  `narrowed_unasked`. Each decision the frozen rule keeps and that a live or kept own
  edge from the source's documents supports is split, whatever its other sources. A run
  finds all of them in one read of the source's lineage (`decision_moves.narrowing_of`).
- **The split.** Each version is judged by its own live lineage (`decision_split.split`).
  One no other source supports moves to the mirror, into one decision for each list
  origin of the items that support it. One another source supports stays; when an item
  of the source gave its text, it is stated again from that source's words, and its copy
  with the item's text moves too. A version to state again that cannot be queued (no
  person of the other source was told a model reads it, or the change reached its cap)
  moves with the versions only the items support. The list origin of an item is the
  address its copy takes in the mirror (its address with the source's id): that copy,
  which carries its list, is sent after the switch, so no two items merge.
- **The mirror's decisions.** Each list origin's part becomes a new decision of the mirror
  at the collection decision's key under the part's list origin, which no version's text
  changes: its base key with the digest (`decision_scope.under_origin`) once every live
  server writes that form (`decision_gates.narrowing_keys_ready`), and before then the
  whole key with the digest after it (`decision_scope.after_key`), as an older build
  copies it (the two are one key for a key with no suffix); then
  `decision_scope_keys.recorded_key`. A per-item decision a widening moved into the
  collection, narrowed back to its own list origin, derives its own key, which the
  collection holds, so its part's copy goes at that key disambiguated by the part's scope.
  Its versions are written oldest first through the extractor's write
  (`decision.copy_version`), with `scope` and `origin_item` the address of the part's item
  in the mirror, which the per-item read admits the decision through, and the decision's
  pin, the first under a key the mirror does not hold (`absent`) and each next one at the
  previous one's hash. The decision's review records follow (`decision_moves` store
  `copy_reviews`), each whole so that withdraws and clears fold on the copy as on the
  decision, but with its reason and note kept only when the content it was made on and the
  content it left are both the text of the part's versions: a person's words about a
  version of another part, or one that stays, never reach the part's readers. Then comes
  the attestation they project (`decision_review.project_copied`), and last the part's
  edges with the copies' record ids; an edge that names only versions the copy does not
  hold (a proposal's) is not copied, a copied edge keeps no quote of such a version, which
  would read as a quote of the copy's active version, and a copy whose review records were
  written short gets no edge, so it never reads as whole. A repeat reads the copy an
  earlier run left: when it holds the part's first versions in order (said at the same
  time, stating the same texts), cut off partway or outgrown by a version its item
  supports since, the repeat writes the rest over the copy's served hash, then the review
  records and every edge that names other versions than it should. A copy that holds the
  part's edges, which go last, and a version said when each of the part's versions was is
  whole: the repeat copies only the review records it lacks. So a settle cut before it
  dropped the source's edges, after it purged versions whose copies stay or stripped
  versions whose copies keep their words, is finished by the next run. A split begun at
  the other key form, before or after the mark changed, goes on from its copy there (rule
  1124). A copy is judged by the records its key holds before any row's citation: a key
  whose first records copy the part's first versions in order is the copy, at either
  form, and is taken before a row no record states, and such a row at the form the mark
  names before one at the other, except that a copy at the other form holding records
  past the part's gives way to a copy, or such a row, at the key the run derives, which
  an earlier build that passed it over leaves there: the run goes on from that one.
  Records past those copies (a mining's revision of the copy, or a version the part no
  longer holds), which no run removes, otherwise leave the decision `refused`, nothing
  written over them. A key, in either form, may serve a row whose text
  no record ClickHouse holds there states: a mining and a copy each write a row before
  its record (`_write_decision`, for every version), and under Postgres a record whose
  send to ClickHouse failed lands later, with the publish loop. Under ClickHouse alone a
  record write lands or fails at once, so such a row stating the version the copy writes
  next, at the key of a decision no widening moved into the collection, is the copy's
  own, cut off between its row and its record: the next run writes that version again
  over it, with its record, and goes on. A copy that holds a record of each of the
  part's versions writes no version, so it takes the review records it lacks and its
  edges whatever its head states. Otherwise nothing is written there, and the decision
  is left `unrecorded`, with no review record copied onto the row's id and no version
  copied twice, while the row may be another's (`decision_narrowing._waits`): it states
  no text of the version the copy writes next (a mining's revision, an edit or a
  redaction of the copy); it cites a document of the mirror at the copy of a decision no
  widening moved, whose copies' rows cite what the decision cites, so it is a mining's
  revision whatever its text; or the key holds no record and the collection's decision
  cites the mirror, as one a widening moved into it does, so a mining of the item's copy,
  whose first row cites the mirror as the copy's would, may state the part's own text
  and is said at the item's time, as the part's version was, cannot be told from the
  copy; or, under Postgres, a record the authority holds at the key and ClickHouse lacks
  states it (`kind_records`), a copy whose send is pending. A row that names a document
  of the mirror otherwise is a mined decision, and the part goes beside it at once
  (below). A row under any memory id the collection's key has held, which a move of the
  decision whole stopped before its records leaves, is no copy: the move goes on from
  it. A decision nothing stays of waits so too, rather than moving whole beside such a
  row at its keeping part's key, which may be a copy an earlier run made of that part
  (below), unless that copy is whole, which takes only the review records it lacks.
  The retirement worker counts the decisions left `unrecorded` (below), and no answer
  names them. When the key holds a record of that copy, the copy is the run's own and
  the decision is purged whole once it is done, so its writer's own edit is read first
  and leaves it `edited` (below), or `unrecorded`, not named, when only texts and times
  tell that copy from a mined decision (below). When the key holds no record, the row
  may be another writer's, and without it the decision would move whole with its edit,
  so no edit is
  read until a record tells. Most such waits end on their own: a pending send
  lands with the publish loop, and a mining cut off before its record is mined again at
  the next pass, whose record, which takes no precondition, states the row when that
  mining derives the same key. These do not: a mining's row whose record never lands,
  its tries given up (`failures.GIVE_UP_PASSES`) or its next mining deriving another
  key; a row that states none of the part's versions at a copy that is not whole; and
  the first copy of a decision a widening moved into the collection whose record write
  failed after its row. No column of the row can name the narrowing that wrote it
  without a reader seeing it, so the run cannot take that last row for its own. Each
  leaves its decision `unrecorded` at every run, readable to the whole collection, until
  a mining of the mirror records a decision at that key: past a copy's records that
  record leaves the decision `refused`, and at a key that holds no copy the mined
  decision is judged as below. A switch of the source back to
  be read by the whole collection ends the owed split, with its count, and leaves the
  row: the widening moves back the mirror's decisions that hold an edge from the
  source's documents, which none of these rows holds, and no token opens the mirror, so
  a later narrowing of the source derives the same key and waits on that same row again.
  The mining of the item's copy derives the
  same key when the copy's list names no origin, so a split run after the copies
  retired (an owed one, below) can find there, in either form, the decision the mirror
  mined from that copy, served or retired by the cascade, which keeps its records and
  turns its edges `retired`. It is never taken for a copy of the part, whatever its texts
  and times (`decision_narrowing._mined`): it holds no edge at a document of the part,
  since a part's edges are at the collection's documents and a copy writes those alone,
  last, and it names a document of the mirror by the citation (`source_resource_id`) a
  mining writes with its first row, before its record and its edge there. For a
  decision no widening moved, a copy's rows cite what the decision cites, so a key whose
  first records copy the part's first versions is mined only when the first memory
  version stating its first record cites a document of the mirror, or no version
  ClickHouse holds states it (`decision_narrowing._mining_wrote`): whoever wrote that
  record holds the key, and a later record a mining wrote is past the copy's. So a mined
  decision revised since stays mined, and a copy a mining revised since, whose row,
  record and edge now name the mirror's document, stays the copy, which waits on the
  mining's row and is `refused` once its record lands, even when that record states the
  part's next version said when it was. Those versions are read (`decision_moves` store
  `key_citations`, one keyed read of `loom.memory_versions`) only while the key bears a
  mark a mining leaves: it serves no row, or its row or an edge there names a document
  of the mirror. Under Postgres the decision is left `busy` while the authority's
  journal holds a version of the key ClickHouse lacks that may have written one of
  those records: one older than the first version stating it, or any while no version
  ClickHouse holds states it. A later version, such as a mining's revision not
  delivered yet, changes no judgment, so the writer's own edit is read first. Any other
  key that names a document of the mirror, by an edge there that
  is not deleted or by its row's citation, is mined. A copy's rows cite what the
  collection decision's head cites, a document of the mirror for a decision a widening
  moved into the collection: for that one the citations tell nothing, so an edge at a
  document of the mirror marks a mined decision, and a key that holds no edge yet (a
  mining's first rows, or a copy stopped before its edges) is judged by its texts and
  times. A decision mined at the key under
  the part's list origin sends the part's copy beside it, to that key disambiguated by the
  part's scope (`decision_scope.disambiguated`), which only the item's list reads too; one
  mined at the other key form leaves the part at the key the run derives; and one at a key
  the key lookup chose is never copied onto (`refused`). A key that holds no record and
  serves no row but holds another decision's live or kept edges, as a removal whose rows
  went leaves them, is taken as a mined decision's is: the part goes beside it. The key
  the part is copied to that holds such edges (the key the lookup chose, or the key
  beside when it holds them too) is purged whole first, as a keeper move purges the key
  it moves to (`decision_narrowing._clear_edged`, `decision_moves.purge_left`), and the
  part is copied there once that purge is confirmed and no link names the key, `busy`
  until then: its edges would share those edges' sort key at a document both cite, and
  nothing else removes them. While the key under the part's list origin holds no copy of
  the part, the disambiguated key is the part's once it holds anything, so every later
  run finds the copy there, whatever mining did to the mined decision since: withdrew it
  or dropped its edge. Before a run copies a part, it removes what a move of the
  decision whole (below) that an earlier run began left in the mirror, when the move
  stopped and its copy's removal was not confirmed, at each key such a move writes that
  no move of this run goes on at: the decision's own key, where every move begun before
  the mark writes, the key under each part's list origin with that key disambiguated,
  and every other key of the mirror that holds one of the decision's memory ids or
  record ids, or a live or kept edge under such a memory id (`decision_moves` store
  `keys_of_ids`, and under the Postgres authority each key it holds a head of such an id
  at, which ClickHouse may not hold yet), as one under the list origin of a part that
  has left the plan since, its item gone or no longer supporting the decision
  (`decision_narrowing._moves_left`), whatever the run does next, a decision left
  `edited` included. The keeper's keys are kept for its move (below) only while no other
  key holds the decision's rows or edges: a removal takes the decision's rows by its
  memory id, under Postgres its head at every key, so a move going on at one key while
  another is removed would find a history with no head there, `busy` for good. Where
  they stand at two keys, every one is removed and the move starts afresh. What the
  mirror holds at a key is the decision's own when a memory id or a record id there is
  one the collection's key holds, or a live or kept edge there is under such a memory
  id, as a removal whose rows went leaves until its edges are written `deleted`. Each is
  removed under the decision's review lease, as a move's copy left behind is
  ([path changes](#path-changes), Copies left behind; `decision_moves.remove_moved`),
  the move's stamp read once before any key is cleared and deleted once all are clear,
  and no part is copied onto it. With no key to clear the stamp is neither read nor
  deleted, so a move going on at the copy an earlier move landed keeps it
  (`decision_moves._move_stamps`). The decision is left `busy` while any of it is left,
  and `refused` while a write made at its key since keeps it, those rows staying, or
  `edited` either way when its split would lose a writer's own edit (below); otherwise
  no row of the mirror keeps the decision's memory id while the collection holds it. A
  key the mirror holds otherwise leaves the decision as it is, named `refused`. A part's
  first copy waits (`busy`) while a decision's `restates` or `revises` link names its
  key, or those links cannot be read (`decision_lineage_links.key_named`): a purge there
  confirmed with a holder's set not sent leaves such a link, which would name the copy.
- **Nothing stays.** When no version stays, the part holding every version, the
  originating item's first, keeps the decision's memory id: the other parts are copied,
  then the decision moves whole ([path changes](#path-changes)) to the decision's base key
  with the part's list origin's digest (`under_origin`), so the mirror holds no key of the
  whole collection ([per-item decisions](#per-item-decisions), Collisions). That is the
  key a copy of the part takes, but for a per-item decision a widening moved into the
  collection and narrowed back to its own list origin, which keeps its key while a copy of
  its part goes beside it (above). It is that key disambiguated by the part's scope while
  another decision holds it, in the mirror or in the collection. Until every live server
  moves a decision there (`decision_gates.narrowing_keys_ready`), the decision moves under
  its own key, as an older build moves it. A move an earlier run began goes on where it
  wrote while no other decision holds that key, by its rows or its live or kept edges, and
  the decision's rows stand at no other of those keys, whatever the mark: at the
  decision's own key, beside the key, or under it (`decision_narrowing._keeper_key`, which
  reads what the mirror holds there as before a part is copied). Where they stand at two,
  both are removed first and the move starts afresh, as before a part is copied (above).
  One at a key another decision took since goes where a new move goes: to
  the decision's own key before the mark, else under the key while it is free, else beside
  it. What such a move wrote at a key this one does not go on at, or at one another
  decision holds too, is removed first, as before a part is copied (above). A key that
  holds another decision's live or kept edges is taken, as one that holds its rows is: a
  copy there would share those edges' sort key at a document both cite. No decision is
  moved beside another decision's row: it is left `refused` while that decision's row
  stands at the key, a tombstone too, read as the move itself reads the key. Where only
  other decisions' history, records or live or kept edges are there, with no row, the key
  is purged whole first (`decision_moves.purge_left`, as above), whatever else of the
  decision's own is there, and the decision is left `busy` until that purge is confirmed
  and no link names the key: nothing else may ever remove those leftovers once the removal
  that left them is gone, or once a memory retention window took the rows and versions
  and left the records and edges. A move to a key that holds none of the decision's rows
  waits (`busy`) on every later run too while a link names the key or its holders cannot
  be read (`decision_lineage_links.key_named`), since a purge confirmed there leaves the
  key empty. What the decision's own move left elsewhere is removed before any of this. A
  run narrows the decisions of one base key one after another: they derive the
  same mirror keys for a part of one list origin, and a move judges the key it writes at
  under its own decision's review lease alone, so two at once could both find the key
  free.
  Every memory version, a writer's own edit among them, every record, review record and
  edge, and every row the decision's memory id or key names (`decision_moves.MOVE_TABLES`:
  a change request, a code link, an event or instruction reference, a belief source, its
  reinforcement and lexical statistics) goes with it, renamed to that key, and each
  `restates` or `revises` link another decision holds to it names it there. The move's
  first step runs under the review lease its copy holds, so nothing mining writes before
  the copy goes with it: the decision is read again there, unchanged and with still no
  version to stay, every proposal a document outside the part stated is deleted, and then
  every edge of such a document is dropped in any state (the other parts', the other
  sources', and one of the source's documents that supports no version), last, so a delete
  that fails leaves every edge for the next run. A move an earlier run stopped partway
  goes on from the rows it left, which are never read as that part's copy
  (`decision_narrowing._copied_before`): a copy is known by its records, which a move
  writes last and which keep their ids, as a copied part's never do; its
  copy, when the move stops before the collection's purge, is removed at the key it was
  written at, and a link another decision holds to it names the decision in the collection
  again. The key is read before the lease: a move refused there because another decision
  took the key since leaves the decision `busy`, and the next run reads the key again.
  With no such part, or when an earlier run copied that part already (one whose settle
  then found no version left to stay), every part is copied, that copy reused rather than
  made twice, and the decision is purged from the collection, under its review lease and
  read again there unchanged, as below. No part keeps the id then: moving the decision
  under it would take memory versions that hold another part's text, whose redaction in
  place runs as a mutation the move could copy before it applies. Nor does a copy take a
  row the decision's memory id or key names, or a link another decision holds to it: each
  names the whole decision, never a version, so no part can be told it is about, and a
  copy would show it to the readers of a part it may not speak of. The purge deletes them,
  as a retired decision's purge does, and takes the decision's rows under the collection's
  derived shadow as a move's purge of its source does ([the decision
  purge](#the-decision-purge)). Either way, the other sources' documents whose live edges
  went with the decision are asked to be mined again, as for a retired one, once the move
  is done or the purge is confirmed, before the rows the change queued for the decision
  end; a move stopped at its copy asks too, so the decision left in the
  collection gets those edges back. One whose purge was not confirmed asks nothing, since
  a mining beside that purge could write over the row it deletes, and a later run may hold
  those edges no more (the move dropped them, or the purge landed since): the run counts
  each such document (`Narrowed.unasked`, reported as for a retire), and the decision may
  come back only at its next change. The switch's own run leaves the decision `purging`,
  named in its `decisions_left`.
- **What stays.** Under the decision's review lease, with the decision read again and
  unchanged since its copies were made (its head version, its review records and its
  split), the collection's side is settled (`decision_removal.narrowing_plan`): each
  version that moves is purged, each one to state again is stripped and queued for the
  sources that support it (`decision_rederive.for_change`, under the removal's cap
  counted per change, whose room the decisions of one run take one at a time), and every
  edge of the source's documents is dropped. So is another source's edge that supports
  only versions that leave (one to state again that could not be queued, say), and its
  document is asked to be mined again, as for a decision purged whole. A version
  queued is written again by the re-derivation worker; one not written again by its
  deadline is purged, its row `moved` rather than `purged`, since the mirror holds its
  copy. The mirror's decision then joins the collection's: by `restates` when its latest
  version stays, else the later said of the two `revises` the other.
- **A writer's own edit.** An edit through `memory.update_by_id` writes text no record
  of the decision's key states, in any state, so the row and its memory versions alone
  hold it, and the copies are built from the records. The records are read where a
  redaction reads a kind's records (the version mirror, the current rows and, under the
  Postgres authority, the heads and the pending record jobs), so a record whose send to
  ClickHouse failed still states its text, and a key past the read's bound fails the
  split rather than reading as an edit. Under that authority a memory version its journal
  holds that ClickHouse, which the versions are read from, does not hold yet leaves the
  decision `busy`, for a later run: it would go unjudged. A decision whose head states
  such an edit is split only when it moves whole under its id, its memory versions going
  with it, or when the version its row serves stays as it is. Otherwise, when that
  version would leave or be stripped, or the decision would be purged, it is left
  `edited`, nothing copied or purged: splitting it would delete what its writer wrote and
  never asked to delete. A decision purged whole is also left `edited` when an earlier
  memory version, one that a later version replaced, holds such an edit that a redaction
  has not replaced. A version the extractor retired is no edit: its record stays,
  tombstoned, and its memory versions keep its text.
- **Returned.** A decision whose active version a narrowing's row stated again, and no
  person confirmed since, waits in the Review queue as `returned`, at every date, naming
  the person whose confirmation of that version stood: the newest standing confirm or
  correct made at a content hash of the memory versions that held the version's words
  before its strip, which the row keeps (`scrub`, only that version's for a narrowing),
  never one of another version, and no one when none stands.
- **No disclosure at the switch.** A moving version cannot be kept readable to the whole
  collection by a disclosure made with the switch: the items' lists reach the mirror
  only with the copies the switch sends, so no person's place on them can be checked
  when the split runs, and a disclosure admitted on a role alone would show an item's
  text past its list.
- **Preview.** `knowledge.source.worker_assign_preview` answers `decisions.affected` for
  a narrowing: at most 100 of the kept decisions it splits that have a version that moves
  or is stated again, with their versions that move, stay and are stated again (one whose
  every version stays reads the same to every reader after the split, so it is not
  listed); `affected_total` counts every one, and `retire` counts the unreviewed
  decisions another source supports that it retires among the others. Its
  counts and its list come from one read of the source's lineage
  (`decision_narrowing.preview`), and the list reads the versions of the decisions it
  judges alone. A caller whose label scope leaves a row of the collection out is answered
  `decisions` null, decided before that read: a decision carries the removal entries of
  the documents it was mined from.
- **Left and run again.** One run of a source's split works at a time, under its lease:
  the switch's and its retirement's never split the same decisions together, and a run
  that finds another holding the lease does nothing. A run starts no decision's retire
  or split once its time is spent (the request's `decision_moves.SWITCH_BUDGET_S`, or
  the retirement pass's budget), and a split once started runs to its end. A decision
  whose mutations are behind, whose split changed under the lease, whose copy's key was
  refused, whose copy, lacking a version's record, finds its key serving a row no record
  there states that may be another writer's (`unrecorded`, `decision_narrowing._waits`:
  the row states no text of the version the copy writes next, or cites the mirror at the
  copy of a decision no widening moved, or the key holds no record and the collection's
  decision cites the mirror, or, under Postgres, a record the authority holds at the key
  and ClickHouse lacks states the row), or holding a record past the part's copies
  (`refused`), whose purge was not
  confirmed, whose writer's own edit the split would lose (`edited`, or `unrecorded` for
  a keeping part's copy only texts and times tell, above), that a person
  stands behind and whose versions read none, the extractor holding no active record of
  it (`unread`), that a person stood behind since the run's read (`kept`) or that the
  run had no time to start (`later`) keeps the source's edges, and the answer's
  `degraded` notes `decisions_left`, with a detail that names only decisions left for a
  person for a reason the collection's own rows decide (below).
  The retirement of the copies the switch left in the collection (`source_retirements`)
  splits the source's decisions again first and holds the retirement while a decision a
  rerun may split is left, so their edges still name the source's documents. While it
  holds, the source's next full turn, which waits for the retirement, sends no document
  to the mirror, and another switch of the source's `access` answers `SOURCE_RETIRING`.
  A decision left `edited`, `refused` or `unread` waits for a person, or for a record of
  its versions, not a rerun (`decision_narrowing.FINAL_REASONS`), so once every decision
  left is one of those the copies retire at once, each such decision staying in the
  collection with its versions. Otherwise the hold lasts a day at most
  (`SPLIT_WAIT_SECONDS`), past which the copies retire. The switch marks the split owed
  in the source's sync state (`source_narrowing.SPLIT_OWED`, the entry's time, which
  names the change) in the state write that queues its full turn, under the lease that
  queues the entry. Once no retirement entry of the source waits, each pass of the copy
  age scan runs the split again, within the scan's time, and clears the mark once a run
  leaves no decision, or once the source is read by the whole collection again; while
  the entry waits, its own pass runs the split instead. A decision left for a person
  keeps the mark, so each scan counts it again while it stays readable to the whole
  collection. A run that leaves only such decisions is noted beside the mark
  (`source_retirements.SPLIT_HELD`: the switch, when it ran and how many it left), and
  for an hour after it (`SPLIT_HELD_SECONDS`) each scan counts them from the note
  instead of running the split, which would read each one's review state and history
  again while nothing changes until a person acts; the first scan past that hour runs
  the split, which splits one a person freed meanwhile. A retirement run that leaves any
  decision, or raises, writes the mark when the switch did not (an entry a build N-1
  switch queued), reading the state before it takes the sources lease. The split's lease
  keeps the scan's run and the retirement's apart. A decision so left keeps its edges
  from the source's documents, `kept` once the copies retire, which the split counts as
  it counts a live edge. The switch's `decisions_left` note names each decision its run
  left for a person for a reason the collection's own rows decide, its versions and
  records, by reason (`edited: <key>; unread: <key>`), so the admin who made the switch
  learns which decisions stay readable to the whole collection
  (`decision_narrowing.NAMED_REASONS`). It names no decision left `refused` or
  `unrecorded`, as it names none left `busy` or `later`, and no answer, sync state or
  log names one at any run: rows of the mirror that admin may not be admitted to decide
  both, one bit per decision that every run reads again. A decision whose split would
  lose a writer's own edit is left `edited`, and named: the run reads the edit first
  (`decision_narrowing._edit_lost`), and only a decision with no such edit is left
  `busy` or `refused` for what an earlier move left in the mirror, `refused` for the
  run's own earlier copy of its keeping part holding a record past the copy's, or
  `unrecorded` for the run's own earlier copy of a part waiting on a record, so none of
  these leaves unnamed a decision that a run without the row deciding it names. An edit
  that cannot be read yet, its memory version not in ClickHouse, leaves the decision
  `busy` whatever those answer. The one wait that comes first is on a row with no record
  at the keeping part's key of a decision nothing stays of (above): without that row the
  decision moves whole with its edit and is not named, so naming it `edited` would name
  it for the row. For the same reason a decision a widening moved into the collection,
  whose keeping part's earlier copy holds none of the part's edges, is left
  `unrecorded`, not named, when its split would lose such an edit
  (`decision_narrowing._told_apart`): only texts and times tell that copy from a
  mining's record at the key, stating the part's version said when it was, before the
  mining's edge lands, and without that record the decision moves whole with its edit.
  Once that edge lands the key is mined, and the decision moves whole. A decision no
  widening moved is told apart by its rows' citations, so a mining's revision of its
  keeping part's earlier copy leaves it `edited`, as a run without that revision does. A
  decision is left `refused` for what the mirror holds at the key its part's copy or its
  move goes to (another decision's rows, records or blacklist, a record past its copy's,
  or a write made there since), such as a decision mined from an item's copy, which that
  item's list alone reads ([labels](labels.md#mined-decisions)), and `unrecorded` for a
  row no record states at a part's key. An answer must not depend on a row its caller
  cannot read
  ([access follows the source](document-sources.md#access-follows-the-source)). The
  refusal itself stands, whoever made the switch: a copy written over another decision
  would replace that decision's rows, and a move to its key would share its edges' sort
  key at a document both cite (above), so one would hide the other; and the retirement
  worker runs the same split again with no caller. What such a decision still shows the
  collection's admins it shares with one left `busy` or `later`: the code
  `decisions_left`, and `SOURCE_RETIRING` for another switch while the retirement holds
  the copies. One left `unrecorded` holds them for up to `SPLIT_WAIT_SECONDS`, stays owed
  and is tried again at each run of the split; one left `refused` waits for a person and
  holds them no more than a decision the run split. One thing it shows that a decision
  left `busy` or `later` does not: one left `refused` or `unrecorded` keeps the versions
  that move in the collection after later runs, and its edges from the source's documents
  `kept`, named nowhere, where a decision the run split has lost both and one left
  `edited` or `unread` is named. So an admin who compares the switch's preview
  (`decisions.affected`, with the versions that move), or the decision's `kept` edges from
  the source, with the collection after a rerun can tell that a row stands at a key
  derived from the decision, never what that row holds. This is accepted, since the
  refusal must stand: hiding it would take a narrowing past the mirror's refusal, touching
  rows their writer did not ask to touch, or hiding the collection's own decision from its
  readers. The retirement worker's runs are private work, whose log lines are dropped, so
  each pass counts what they leave, with no key or address, in its status row (the
  `counts` of the `knowledge_source_retire` entry of `GET /v1/admin/workers.status`, a
  platform admin's view of the whole deployment):
  `narrowed_for_a_person`, the decisions left for a person, `narrowed_unasked`, the
  documents left unasked to be mined again, and `narrowed_unrecorded`, the decisions
  left `unrecorded` (above), each summed over every org, of which a count above zero
  pass after pass may be a wait no run ends. The pass's log line, written outside its
  private work, leaves out `narrowed_for_a_person` and `narrowed_unrecorded`, which rows
  of the mirror decide (a decision is left `refused` for what the mirror holds at its
  copy's key), and is not written while only they are above zero. Each run queues under
  the same change id (the switch's source id and when its retirement entry was queued),
  so a version queued once is not queued twice.
- **Rollout.** Nothing is split before every live server reads a scoped key (migration
  519, rule 1059): until then a run reads only whether a decision holds a live or kept
  edge from the source's documents (one key at most). When one does, it answers
  `waiting`, the switch names `decisions_left`, and the retirement of the copies holds
  them as for a decision left, for a day at most; when none does, it answers as a run
  that left nothing. A build that does not know `on_fail` `move` ends such a row as
  `purged`, which purges the same version. A build N-1 retirement worker that takes the
  switch's entry retires the copies at once without running the split; the owed mark the
  switch wrote with the entry, or an earlier retirement run wrote for an entry with none,
  still has the copy age scan of a build N run the split again.

## Reviewing per-item decisions

Who reviews a per-item decision is decided by its item's list first and the caller's
role second (`decision_review_rights`), so a writer of the collection the list refuses
sees nothing rather than a refusal.

- **The rules.** `decision.review` by id reads a mirror decision through
  `decision_mirror.collection_of_id`, as private work until the list admits the caller,
  and answers a caller the list does not admit as missing. An
  admitted caller reviews it as a writer of the collection (`review_rule: writer`, an
  admin among them, since admin outranks writer) or as a person who took part in the item
  the decision governs from (`participant`), with every action, reassignment included.
  The rule is on the review's audit row. Anyone else the list admits reads the decision
  with every action refused.
- **The audit row.** A review's audit row is filed under the collection. It names the
  decision's key, and its `row_labels` names the item the decision governs from by a keyed
  hash of its address (`decision_review._note_per_item_audit`, `audit_label.item_entry`),
  as the `memory.sensitive_read` row of a read of the decision does
  ([per-item decisions](#per-item-decisions), Sensitive reads). So the audit readers serve
  the row only to a caller the decision's own check admits now, and only while the
  decision governs from that item. A viewer of the collection the item's list leaves out,
  a writer among them, is served neither the row nor the decision's key or id. On a
  restricted collection the call also leaves the collection's
  `namespace.restricted_access` row, which names the decision's key and carries the same
  entry, so it is served as the audit row is
  ([per-item decisions](#per-item-decisions), Access rows). A decision purged or moved out
  of the mirror serves the row to nobody. The entry rides every action's row, a
  correction's `dry_run` included. A review row that names its `review_rule`, which only a
  per-item decision's review row sets, and carries no item entry, as a build that wrote
  none stored it, cannot be judged against the item's list: the audit readers serve it to
  no caller, and no count that judges audit rows by their labels counts it
  (`audit_label.PER_ITEM_REVIEW`). A row of a confirm by a person who took part only in an
  item a later version quotes names no rule, so such a row stored with no entry is listed
  as any review row.
- **One item for the participant rule.** A decision keyed by its list origin gathers
  edges from several items of that origin, and a later item may state its current
  version. The participant rule is still judged on the governing item alone (the
  record's `origin_item`, whose list admits the reader), from that item's recorded
  participants (`discussion_reads.participants_of`). `decision.review`, the trust fields,
  the queue's leg and the worklist listers all call `decision_review_rights.reviewers`,
  so a person is a reviewer on every surface or on none. A participant of a later item
  only confirms as the shared confirm rule lets any participant of the quoted item.
- **Judging other people.** Whether the list admits someone other than the caller (a
  writer, a participant or the owner) is read by `item_check.readers_by_item`. It reads
  each item's evidence once for all the people asked, and judges each person once per
  distinct list, so the statements grow with neither the items nor the people. It judges
  the items of a source read under a shared credential, and of a crawl-credential source
  whose approval a read still honours with a listing of its current generation, as a
  read's plan admits that source's copies. It leaves any other item out. It names apart,
  for each item, the people its list refuses whose identity could not be resolved (past
  the identity read's row bound, or rows of several people), since such a person is
  admitted only by a list open to anyone: a refusal of them proves nothing, so a check
  that rests on one of them claims nothing, and leaves the other people asked about the
  same item judged. A left-out item, a failed read, or a collection whose writers cannot
  all be named (`readers.people_holding` answers None) claims nothing. Every rule below
  therefore fails toward serving less: a decision is never withheld from a reviewer on a
  guess, and an owner is never linked on one.
- **No reviewer.** A decision whose list admits none of the collection's writers and no
  participant who reads the collection has no reviewer (`unreviewed`,
  `review_state.NO_REVIEWER`). A participant reads it when the account that holds their
  recorded email verified has a grant on the collection (`readers.holding`); the list
  check is asked about no one else, since a person with no grant reaches none of its
  decisions whatever the list says. Its readers see each action refused `no_reviewer`,
  the queue's default view and every count leave it out, and `memory_key` still lists it.
  An item with a participant known only by a person key that none of its recorded emails
  gives (a chat handle with no email) claims nothing, since no list check can ask after
  that person. The queue reads a mirror leg of at most `decision_mirror.leg_size(limit)`
  rows a page, so its `total` counts the per-item decisions only as far as that leg read.
  A page that leg would leave empty reads on from where the leg stopped, twice as many
  rows each time, until it holds a row, the mirror ends or it read
  `decision_mirror.MIRROR_FETCH_MAX` rows; only then is a page empty with a next page,
  which the dashboard and the CLI word as a part of the list with nothing in it. The
  `discussion_decision` count and a collection admin's `no_reviewer_count` read at most
  `decision_mirror.MIRROR_FETCH_MAX` mirror rows; past that the kind is `capped`, and the
  admin's count `no_reviewer_capped`, a floor, once its per-item part counted a decision,
  since a caller it counted none for would learn of rows their items' lists refuse them.
  The worklist's `discussion_decision` entries are the newest of the rows both parts
  read: a worklist has no next page, so no row is left past the mirror part's bound. The
  admin's count is served on the first page of a list that names no kind, `memory_key` or
  `source_uri`, over the default view at every date whatever the list's other filters, so
  no filter narrows it to tell the decisions apart. Every read these rules make, the
  mirror's key pages, owned rows, records and participants and the reviewers' grants,
  runs as private work, as the list check's own do, so an answer that serves no per-item
  decision is the same, its statement count and bytes read included, whatever the mirror
  holds. The queue's leg, the admin's count and the worklist's per-item listers read none
  of them for a request no per-item decision can be served to (an audience, a scope that
  serves no per-item content, a read outside a request: `decision_mirror.serves_items`),
  and their list check raises when its plan's read failed rather than list none. The
  records and participants that decide who reviews are read as decision statements
  (`ch.decision_reads`).
- **The owner.** A write of a per-item decision that sets its owner (`_write_decision`,
  and `_write_history` for a version said before the current one, in a mirror namespace,
  naming an owner other than the one the active record stores) keeps the owner's person
  keys only when the list admits a reader of the collection who holds one of them
  (`owner_for_write`); otherwise the owner is stored as a name alone
  (`decision_people.owner_name_only`). A write that keeps the stored owner, such as a
  correction of another field or an outcome, leaves it as stored: the reads judge it, so
  such a write never unlinks an owner no one replaced. The holder is found among the
  item's recorded participants, by the email whose key the owner holds, and checked as a
  reader of the collection by the account that holds that email verified
  (`readers.holding`), so an org-wide collection links an owner who took part. Only an
  owner no such email names as a reader of the collection, such as one who took part
  under an account with no grant there and reads it through another, is looked for among
  the collection's readers (`readers.people_reading`), which cannot be named for a grant
  to everyone, a group of groups or past `readers.READERS_EXPAND_MAX` people: such an
  owner is stored as a name alone. A read applies the same check (`served_owners`), so an
  owner the list stops admitting is served as a name alone at once, with nothing
  rewritten, and a filter by `owner` on `memory.list` or `decision.precedents`, or the
  queue's `participant_mine`, does not reach the decision through that owner
  (`owners_unserved`). The row's served `tags` still hold the people tag such an earlier
  write stored, a keyed person key and no address; nothing is rewritten to remove it.
  Decisions whose owner was judged refused are listed to their reviewers under the queue
  kind `owner_unadmitted` and counted by the worklist kind `decision_owner_unadmitted`,
  both from `unadmitted_owners`, which reads the mirror's open owned rows newest first
  from a cursor: the entry counts the newest `decision_mirror.MIRROR_FETCH_MAX`, `capped`
  when more are, and the queue reads as many a page, so its first page reaches what the
  entry counts and its pages reach every one. A decision whose owner left is
  `owner_inactive`'s, unless it is `high`: `owner_inactive` names no `high` decision, and
  the owner of one is judged by its item's list whether or not they left. An owner who
  cannot be judged is served as a name alone and listed by neither. Neither lists an owner
  a write stored as a name alone: the record then names no person a read can judge, as for
  an owner name no person was ever found for, and telling the two apart would take a mark
  stored on the record, where these rules store nothing else and decide from the list as
  it stands at each read. A reviewer links such an owner through
  `decision.review correct`, as any owner who names no person.
- **Departed owners.** `decision_owner_inactive` counts a collection's own decisions for
  its writers and, for any caller, the per-item decisions of the mirror that caller
  reviews (`inactive_owned`), each person's counts summed. That read takes the newest
  `decision_mirror.MIRROR_FETCH_MAX` of the departed owners' open decisions, and the kind
  is `capped`, its counts floors, when more are and the read counted one the caller
  reviews: a caller it counted none for is not told of rows their item lists refuse them.
  Both per-item kinds read the caller's spellings only for a collection with a live
  mirror.
- **Shared reads.** The worklist's listers and the queue's legs read the same mirror rows
  in one request, so each decision's record and each item's participants are read once
  per request (`records_by_id`), and each item's list is checked once per principal of
  the request under its per-item scope and audience (`decision_mirror.admit`); a failed
  check is made again. The collection a mirror mirrors, its readers by person key and the
  caller's spellings and person keys (`decision_trust.caller_ids`) are read once per
  request too. A write's owner check reads the item's participants again, since a worker
  pass that indexes items and writes their decisions shares one request context. A
  worklist read of a kind that reads its caller is shared only by calls of one principal
  and token on one org host under one per-item scope and audience, and each call it
  answers takes its mirror mark.
- **Limits.** The Marked wrong view folds no per-item decision. A writer whose role comes
  from a token claim alone is not among the people a no-reviewer check names, so a
  decision such a writer could review may be counted as having no reviewer. That writer
  still reviews it, since a caller's own rights come from their token and are checked
  first.

## Retiring one source of a decision

When the support check finds that a document no longer states one of the extractor's
decisions, the retire step takes the decision's review lease and reads again the edges
written for its current row (`decision_current.key_edges`; an earlier incarnation's edge
is no source) and its held versions: the run's own lineage holds only this document's
edges. While another document's `live` or `kept` edge supports a held version, the step
retires each version no remaining edge supports (`decision_current.retire_versions`):
its record is tombstoned, the version said latest among the rest becomes the active
record with the next ordinal, the memory row moves to it, and the intervals tile again.
It then drops this document's edge, last, so a run after a failed retire finds the edge
again, and waits for the delete to apply before it lets the lease go, so the next run on
the decision does not count the dropped edge among its sources; the decision stays
(`retired_sources` in the report). A version a person or process stands behind, or one
with a recorded outcome, stays, and the row is tagged `source-changed`; with no version
left the row is deleted. With no other source that supports a held version, the decision
goes as it always did: deleted, replaced by its heir, or tagged `source-changed` when it
is frozen or its own edges mark a person's restore
(`decision_lineage.restore_marked_by`), which the cascade's next pass keeps on them
(R8). A delete first drops every live edge of the decision read under the lease, this
document's and another's that names a proposal or no held version alike, since a
tombstone under a live edge reads as a person's delete to that edge's document; once the
tombstone lands, the key's pending proposals turn `superseded`. The step settles the
versions even when none is to be retired, and a settle moves the memory row whenever it
states another version than the active record, so a row write that failed after its
restamp is made by the next run; a row a person or process stands behind keeps its text.

The rolling leg finds the decisions resting on a rolling copy by their edges alone
([rolling sources](source-governance.md#rolling-sources)), so the step never drops such
an edge: dropped, it would leave the versions holding the copy's text with nothing that
purges them when the copy's range comes due. When the run mines a copy the decision mining
worker recorded, or the row carries a window tag, each `live` edge the step would drop is
written `retired` with `rolling_expired` instead (`decision_extract._stamp_window`), unless
it carries a privacy cause already, which the cascade purges by, or a legal hold covers
its document (a namespace whose holds cannot be read holds every document). A held edge
of a row the step deletes is written `retired` with no cause (`decision_extract._let_go`),
and one of a row that stays is left `live`; the rolling leg stamps both once the hold is
released. An edge rewritten since its read is missed, and the step leaves the row to the
next run. The cascade then purges at its next pass what rested on the copy, early rather
than when its range comes due: a deleted decision whole (R2p), a standing one version by
version. A run on such a copy retires no version itself when another document supports
one: a retired version's record is no longer one the version-by-version purge reads. So
when the run placed a change onto such a decision and a version its edge named before is
left with no source, it stamps its edge, which now names the change: an address holds one
edge, so the change goes with the earlier version, and the copy's next mining places it
again. `retired` rather than `live`, so the tombstone does not read as a person's delete.
A person's delete of such a row keeps its edges for the same reason: where R4 would drop
them, R4w turns them `retired`, whether or not a document is gone, for the rolling leg to
stamp when the range comes due.

A document that is one of several sources (its edge names the versions it supports) never
revises the decision in place. One that still states it keeps its edge, refreshed with the
document's revision, section and quotes and still naming the versions it supports, its
check flags found in the words of the version it names, and the row gains the run's
repository tag; the row's text and files stay those of its current
version, and a `source-changed` tag stays. The support check judges what it stated: the
newest-said of the versions or the proposal its edge names, a proposal in any state, so
one a later proposal superseded or a reviewer declined is not proposed again while the
document still states it. When it now states it otherwise, the run places what it states
onto the decision as a change by said time (`decision_lineage_write.place_change`, no
search or model call): a version, a history version or a proposal, and its edge is
rewritten to name that alone, stance `changes`. The retire step then retires the version
the document no longer supports and keeps its edge, and the next mining finds the change
stated. A change left for the next mining (`deferred`, as every change is in a dry run)
leaves the decision, its versions and the document's edge as they are: the document still
states the decision, so the retire step neither drops its edge nor deletes the decision,
and the next mining places the change.

## A removal, version by version

A decision with several sources holds versions that different documents stated, so a
removal of one document takes only what that document gave. Once every live server keeps
one record per mined decision (`decision_gates.versions_ready`), the cascade judges a
served decision version by version (`decision_cascade_acts.by_version`) when a privacy
removal took one of its own documents, or when some of its own documents are gone with
no privacy cause and another is left. A decision with an own `refused` edge, or whose
earlier edge a privacy removal marks, is judged whole by the rules above, and so is one
whose every document went with no privacy cause. Before the mark every edge supports
the active version, and the rules above decide the whole decision.

The plan is pure (`decision_removal.decide_versions`). A version's sources are the own
edges that support it (`decision_versions.supports`). Its author is a source whose stance
is `states` or `changes`, or '' (an edge an earlier build wrote, which supports the
active version); every source of a version derived again from its remaining sources
(`rederived_from` set on its record) counts as its author. A version is live while a
source at a document that is left is `live`, `kept` or `retired`. A person or process
stands behind the active version as [the frozen rule](#the-frozen-rule) says for its
row, and behind any other version whose record holds a recorded outcome, as for the
per-edge retire, or that a standing review names: a person's confirmation or correction,
or a process's check, not withdrawn or cleared, of the content of a memory version that
held the version's text (`decision_reviews`). A decision with more review records than
one read folds is judged whole. A provider's terms (`TERMS_CAUSES`) do not hear any of
that for a version they strip.

| Version                                                                                 | Action                                                                                                                                                                    |
| --------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A person stands behind it, and it lost its last live source or its author               | `keep_source_gone`: it stays, marked `source_gone` once no live source is left, without the people fields its removed author's source gave it (basis `stated` or `field`) |
| A person stands behind it otherwise                                                     | `keep`, its `source_gone` mark taken off while a live source supports it                                                                                                  |
| Not live, and a removed source supported it, or a privacy removal found no source of it | `purge`                                                                                                                                                                   |
| Not live, its documents gone with no privacy cause                                      | `retire`: its record is tombstoned and the history keeps it                                                                                                               |
| Live, its author removed                                                                | `rederive`: stripped and stated again from its remaining sources ([re-derivation](#re-derivation)), or purged as `purge` is when they may not state it                    |
| Live, only restating or folded sources removed                                          | `keep`: its text and people fields stay, since none came from them, and its `source_gone` mark goes                                                                       |

The current version is the one said latest among those that stay, write time breaking a
tie, never the one written last. With none left the decision goes whole: `delete` under
a privacy cause, else `retire`.

The plan is applied under the decision's review lease, never waited for, once the head
and the own edges read again stand as the batch read them (`act_versions`,
`decision_purge.settle_versions` and `purge_versions`). No protection rule judges its
writes (`protection.exempt("source_purge")`, as for the delete): the plan keeps what a
person stands behind unless a provider's terms took its source. When the row would move
to the version left while a lock refuses its change of value, nothing is written: a
privacy removal sends the decision whole to the delete, which no lock holds back, and
any other removal waits until the lock lapses without keeping the namespace behind: the
key's live edge at the gone document brings it back at the namespace's next sweep. When
the plan makes another version active while an own edge names no version (one written
with no version named and never pinned, which supports whichever version is active),
that edge is first pinned to the active version, as a placement pins it, and the key is
planned again at the next pass: a replay after the settle would read it as a source of
the new one. Under the key's other name, unless a person or a process stands behind the
row served beside the head there and no provider's terms took a source: the row beside,
when it states a text the plan takes, goes first, tombstoned, and a privacy plan that
purges, strips or scrubs then purges that name alone on every pass until nothing of the
key is left there, or, where that name holds a row no verdict judged or a served row
stating a version the plan keeps, redacts there only the memory versions that state a text
it takes, tombstoning first a row no verdict judges while it is live; its own purge and
edges wait meanwhile ([deciding](#deciding)).
Then:

1. The records of the versions that stay and change are restamped
   (`records.restamp_records`): an emptied people field in the erasure form, which
   writes the record's new row again at the version it was first written at, keeps that
   copy and deletes the record's other lower rows and the conflict rows holding an
   emptied person (every conflict row naming the record when an emptied field holds a
   value no person key reaches: a due date, or a person or group named without keys),
   and the `source_gone` mark alone, set or taken off, by an insert, so that record's
   history stays.
2. The versions are settled (`decision_current.retire_versions`): a retired version is
   tombstoned, and each purged one is held until its purge with an empty interval (its
   `valid_to` at its own start), superseded when it was active, so `memory.record.query`
   about any time answers the version left in its place; the latest-said version left
   is made active with a revision above the ordinal read while the purged records
   still stand, so it never falls back to a revision a confirmation holds, the
   intervals re-tiled, and the memory row moved to it unless a person stands behind
   the active version. A pin holds the row, so it stays on the version the row moves
   to when a provider's terms purged the pinned one, as every move of the row keeps it;
   an attestation, which binds the text, does not. When the row cannot state the
   version left because the blacklist refuses its text, the decision goes whole as with
   none left; so does a privacy removal when a lock set since the plan's read refuses
   the move, and any other removal then waits until the lock lapses.
3. The people tags of the extractor's row that the current version does not hold, once
   the fields its removed author's source gave it are emptied, leave that row, and no
   other writer's row at the key. A tag names a person in one field, so a person the
   version still names in another field loses the tag of the emptied one. They are
   read off the row rather than the versions, so a pass that stopped after step 1
   emptied a field still finds the tag that field left.
4. A provider's terms purge the rows derived from the decision
   ([terms causes](#terms-causes)).
5. The memory versions that held only the text of a version that goes are redacted
   (`curation.redact_version`, past any lock, as an erasure step), with the reason
   `source removal`, which `memory.redact` refuses from a caller: replayed after a
   restore, such a redaction purges only the records that state the redacted text.
6. The records of the versions that go are deleted (`redaction.purge_kind_records`,
   the Postgres heads and pending record publishes first), and so are the proposals a
   removed document stated.
7. The edges at a removed or gone document that support a version kept with no live
   source left are written `kept` with its reason and the document's cause, their
   quotes, check flags, speaker and person keys emptied under a privacy cause; any other
   `kept` or `retired` edge at a document that is left goes `live`, once the versions it
   supports no longer read `source_gone`, which every edge the cascade turns `live` takes
   off first, under the decision's review lease; every other edge at a removed or gone
   document is deleted, and so is an edge at a document that is left that supports only
   versions that go, which would name no record (that document's next mining places it
   again). An edge at a document gone with no privacy cause is deleted rather than
   written `retired` as the whole decision's retire writes it: a served row whose own
   edges are all `retired` reads as a person's restore (R8). So `knowledge.restore` of that
   document, which restores the decisions retired from it whole, does not bring back a
   version retired for it; that version comes back only when a mining of the document
   places it again. While the row's own edges mark a restore (one `kept` for it, or
   every one `retired`: `lineage.restore_marked`), an own edge that carries it
   (`retired`, or `kept` for the restore) at a removed or gone document is written `kept`
   with `kept_by = restored` while a version it supports stays because a person or
   process stands behind it, live or not, so the restore holds until every document is
   back. While they mark one and a gone document is left, the active version's reason is
   that restore, whatever reason the row took since
   (`decision_cascade_acts._active_frozen`), as R8 keeps it, so an edge newly kept for
   the active version carries the restore too. A `retired` edge a document's restore left
   beside a `live` one marks no restore: it is kept with the version's reason, or
   deleted, as any other edge at that document.
8. The lineage link set is sent as the plan left it, under the same lease. When a
   privacy removal reached the decision, the set is first sent without the removed
   sources and with `erase`, before step 1, so an erase that is not sent leaves the key
   for the next pass with nothing written ([lineage links](#lineage-links)).

Steps 1 to 3 delete nothing from the mutation tables, so they run at once, as a delete's
phase 1 does: neither the row nor a record read about any time states a version that
goes. While the mutation tables are behind (`decision_purge.mutations_behind`, the check
the whole decision's purge makes), a plan that purges a version leaves steps 4 to 6 and
the deletes of step 7 for a later pass, counted `purge_deferred`, and writes the rest of
step 7: the edges it would delete at a removed document keep their state but take its
cause and lose their quotes, check flags and speaker, so the served decision quotes
nothing of that document meanwhile. Until the deferred redaction of step 5 runs,
`memory.history` still serves the memory version that stated a purged version, and
`loom.decision.purge.lag_s` counts the wait from the removed document's removal.

The edges come last, so a pass that stops earlier finds the key again and runs the plan
once more; a step whose rows are gone or already settled writes nothing. A head or edge
moved since the read, a busy lease or a failed step leaves the key for the next pass.
Each applied plan writes one `decision.cascade` audit subject with the action
`versions` and the counts `versions_purged`, `versions_retired` and
`versions_rederiving`, which the pass's outcome also counts.

## Re-derivation

A version whose author a privacy removal took, while another live source still supports
it, is stated again from the words of its remaining sources. It is a step of the removal,
not mining: no source's mining switch, budget, queue or quiet period holds it back. Once
every live process runs the migration that adds `loom.decision_rederivations`
(`decision_gates.rederive_ready`; before it such a version is purged), the removal's pass
(`decision_cascade_acts.act_versions`) sorts its `rederive` versions
(`decision_rederive.rederivable`):

- A remaining source counts only when the people whose words it holds were told that a
  model reads them, as mining reads it: the answer of the source the document's
  `source_name` registers (`mining_notice.notice_holds`: the documents of one source read
  it and its sync state once), and for a document of no registered source, told unless
  its address names a chat channel, whose notice only its source records. A version with
  no such source is purged, reason `notice`.
- One removal states again at most `memory_decision_rederive_max_per_removal` versions
  (default 1000; 0 purges them all), counted over the versions it queued in every
  namespace: one it purged in a pass without queuing it (for want of a notice, past the
  cap, or with the decision deleted whole first) takes no room.
  Past it a version is purged, reason `removal_cap`.
- A provider's terms purge the version, whatever its sources.

A replay of the removal's pass, after one that stopped before its edges, keeps what the
earlier one did: a version it queued keeps its row, with its tries and spend; one its
remaining sources stated again since stays as it is, neither stripped nor queued again;
one it purged is purged again with no second row; one it queued that the replay purges
otherwise, its last remaining source or its last told one gone since, is purged with the
reason `gone`. A row of the removal shows that a pass past the gate wrote it, so a replay
keeps the rows whatever the gate answers then (a fleet read can fail); the gate decides
only whether a version with no row is queued.

Each version kept for it is queued first: a `pending` row with its told sources, due 24
hours after the removal's privacy record, which the worker leaves until the pass has
redacted the memory versions that held the removed words. The pass then releases it
(`released`, its next try now), so the worker never states a version again over words a
replay would still have to find. The row also keeps the numbers of the memory versions
the pass redacts, as read before the strip: the strip changes the version's statement, so
a later read no longer maps those memory versions to it, and a replay of the pass or the
expiry redacts them from the row whatever became of the version. The same pass then
strips it. Its record is restamped in the erasure form with its texts (`scenario`,
`reasoning`, `outcome`, `alternatives`, `due_text`) empty and the people fields its
removed author's source gave it gone (`decision_rederive.stripped`); its category, scope,
item, review keys and other people fields stay. A due date a person gave or confirmed
stays without its wording, which may be the removed source's, and a version stated again
has no due text: the try writes the four statement texts only. When it is current, the
memory row takes an empty memory version (`decision_current.retire_versions`), so no
statement is rendered over the empty texts and no earlier version is served in its place.
The settle then retires the decision's vectors, so no search finds it by the text it
stated; a retirement that fails is made again by the decision's next settle.
The memory versions that held its text are redacted as those of a purged version are. A
version purged in the pass for want of a notice or past the cap leaves a `purged` row
with its reason, so the removal's counts hold it. When no version can stay and the
decision is deleted whole, the versions its remaining sources could have stated again get
`purged` rows, a queued one with the reason `gone` and one the pass never queued (no
version left, or a lock read before any write) with the reason `deleted`, after the delete
has taken the decision out of every read; until then a stripped version is served as
being stated again.

The `decision_rederive` worker runs every 60 seconds, with or without a model: its purge
at the deadline needs none. Each pass first purges every pending row past its deadline,
whatever its next try (`decision_rederive.expire`), then tries the released rows whose
next try came, the earliest next try first and then the earliest deadline (`run_one`): a
row that waited or failed has its next try moved past now, so it goes behind every row
whose try came before, and one namespace at its cost cap never fills the read ahead of
another org's rows. It reads the two kinds apart, at most 200 of each, so late rows whose
purge keeps waiting never crowd out a try. Every write over a pending row runs under the
decision's review lease, after a read under it finds the row pending as it was read: a
copy of the worker holding an older read leaves the row to the copy that moved it. A try:

1. It waits, with no try counted, while the lease is busy, or while the namespace's
   daily cost cap is reached or an org hold stops the call (reason `cap`).
2. It reads the quotes of the remaining sources' edges that support the version, and the
   label their documents give the decision (`decision_lineage_write.decision_label`, the
   label every worker-side derivation takes). A label the decision cannot keep fails the
   try (`label`).
3. It makes one model call (`decision_extract.rederive_prompt`), booked on the ledger to
   the decision's namespace with a remaining source's id and the removal's id
   (`removal_id`), and on that source's spend rows with the kind `rederive`. The source
   is a per-item one when any remaining source is (its row is then marked, as a per-item
   source's work is), else the first registered one, else the uploads of the first
   upload's namespace (`mining.uploads_source`), as the mining worker books an upload's
   work (`decision_rederive._source`). The call
   may take as long as the deployment gives any model call (`llm_request_timeout_s`) and
   fails as the provider's past it. A pass starts tries in its first 40 seconds, and a
   call only with that whole time left: the pass's deadline holds one such call and its
   writes after that span, so the pass's end never cuts a call short; with less left the
   row waits for the next pass, with no call and no try counted.
4. It keeps the reply only when the reply states a scenario and an outcome and one of its
   quotes is found in the remaining sources' quotes (`decision_extract.ground_restated`).
   Otherwise the try fails: `support`, or `provider` for no model, a failed or timed-out
   call or an unreadable reply.
5. It writes the texts back in place (`records.restamp_records`, not the erasure form,
   so the schema's required fields are checked): the same record id, so its edges and
   the history still name it, with `rederived_from` the remaining sources' addresses.
   The empty memory row moves to it with the label of step 2, and the row turns `done`.
   A write that fails after the call fails the try (`write`), keeping what the call
   cost; when the blacklist or a lock refuses the restated texts, the try brings the
   row's deadline to now (`refused`), so the next pass purges the version.

A failed try leaves the row pending with one try more, its reason, the call's cost, and
its next try 60 seconds later, doubled each failed try up to an hour. A wait of the
moment (a busy lease, a label not yet storable, too little of the pass left for a call)
keeps the reason the row holds.

At the deadline the pending rows of one removal and one decision are purged together,
under its review lease, through the removal's own steps (`decision_removal.expiry_plan`,
then `decision_purge.settle_versions` and `purge_versions`), which make the latest-said
version left current. A decision left with no version is purged whole, and so is one whose
row cannot move to the version left: a lock refuses the change of value, read before any
write, or the blacklist or a lock set since refuses the move. The removal's whole delete
goes past the lock, as the removal's own pass does. It takes the key's rows under both
names ([the decision purge](#the-decision-purge)), but a served row under the key's other
name that a person or a process stands behind (a pin, an attestation, an edit, a recorded
outcome) stays, unless the cause is a provider's terms, since the plan the rows came from
may have read the namespace's row alone (`decision_rederive._kept_under_other_name`);
while the author of that row's content is not read, nothing is purged and a later pass
tries again. Before the purge takes the namespace's name alone under such a row, that
row's history there loses the texts a delete of the whole decision takes, its own text
kept in either stage form, as before the cascade's delete under a row kept beside
(`decision_rederive._redacted_there`, over `decision_purge.whole_texts`): a strip an
earlier build queued, which read no other name, or a plan's redaction there still waiting
at the deadline, leaves such a text. While a version is left, or the read finds no text of
the decision's records or memory versions (under the Postgres authority, before their
publication reaches ClickHouse), nothing is purged and the rows stay pending for a later
pass; a version refused as the row's live head ends the wait, logged and noted a failure
of the pass. Each row turns `purged` with the reason of its last failed try or of the cap,
else `deadline`, and its audit row names its own removal; a decision deleted meanwhile
ends its rows `gone`. The expiry stops at the pass's deadline; a busy lease leaves the
rows for the next pass, and while the mutation tables are behind every purge waits for a
later pass.

While a row is pending, the decision is served with `rederiving: true` by `memory.get`,
`memory.get_by_id` and every decision row a read serves, and the version in
`memory.history` carries it too. When the pending version is the current one, the
decision holds no text and its quote is a remaining source's; otherwise its text and
quote are its current version's. Every review action is refused with the reason
`rederiving`, and `decision.review` answers 409. The review queue leaves the decision out
of every view and count but its `memory_key` filter, which lists it with every review
action refused the same way, and mining defers, with no model call, a candidate whose
placement search finds the decision: only that call names the decision the candidate goes
onto. That deferral is a wait, never a failed try: the document's mining row waits with the
reason `rederiving` and is mined again, however long the re-derivation takes, until a run
places the candidate once it ended.

Each version that ends writes a `decision.version` audit row (action `rederived`,
`rederive_moved` or `rederive_purged`) with its record id, its reason and the removal's
counts as its rows hold them then: `decision_versions_rederived`,
`decision_versions_purged`, `decision_versions_pending` and `decision_rederive_usd`
(`decision_rederivations.receipt`), and counts one `loom.decision.rederive` with its
outcome, `done`, `moved` (a narrowing's version not stated again, whose copy the mirror
holds) or `purged`. The rows hold references only: keys, record ids, the
removal's id and the sources' addresses, never a source's words. Each carries the label of
the decision's head: the worker's own rows take the note its read of the head leaves, and
the `rederive_purged` rows of the versions the cascade's version leg or a narrowing purges,
whose read of the head notes nothing, carry the label of that head themselves ([audit rows
of labelled rows](labels.md#audit-rows-of-labelled-rows)). A row the worker writes for a
decision whose head is gone (`run_one`, `_expire_key`) has no head to read and carries no
label; it names the key alone, no document. A decision purge deletes the decision's pending
rows, which would mark a later decision under the key as being stated again; the rows that
ended stay, so the removal's counts keep every version it ended, a decision it purged whole
included, and a namespace erasure deletes them all. The table holds one row per version: a
later removal that strips a version again takes its row over, and an earlier removal's
counts no longer include that version. The worker's scans of every org's pending rows read
only the granules whose state index holds a pending row, so the rows that ended cost those
scans index reads alone.

## Lineage links

A mined decision's lineage is also a set of links in `loom.item_links`
([decision addresses and lineage links](links.md#decision-addresses-and-lineage-links)),
owned by the decision's address, `decision:<namespace>/<key>`, asserted by
`lineage:decision`, and carrying the extractor's identity tuple, `source_class` `derived`
and the actor of the path that sends it: the caller's, the enclosing stage's (the
cascade's), else the source sync worker's, never the actor of the decision row's last
write (`server/memory/domain/decision_lineage_links.py`,
`server/memory/app/decision_lineage_links.py`):

- `decided_in` from each source lineage keeps: an edge `live` or `kept`, not folded, not
  marked by a privacy removal, and supporting a held version;
- `supersedes` from each held version to the version said before it, in said-time order
  (ingest time for a version that stores no said time), so a history version mined after
  a later one still takes its place in the chain;
- `restates` or `revises` from the decision to a decision of another link scope that it
  states again or changes.

Each lineage event sends the decision's whole set: the link writer writes what is new and
tombstones what the set leaves out. The set is read and sent under the decision's review
lease, and only for the row the lease was taken for: a row written under the key since
leaves the set to the decision's next lineage event, and a key whose row is gone sends an
empty set with `erase`, never one rebuilt from a row read before the lease. Every read a
set is built from is a decision statement. A decision that is no longer served (deleted,
tombstoned or marked wrong) sends its `restates` and `revises` links alone: they live only
as its links, so a set that left them out would lose them for good, and once the decision
is served again its set holds them beside its sources and versions. A link to a decision
no longer served resolves to nothing. A set that finds the lease busy, or fails, waits for
the decision's next lineage event, which sends the whole set again.

- **The extractor** sends, once every write and the retire step of its run are done, the
  set of each decision the run wrote, revised, restated, placed a version onto or dropped
  a source or row of, and of each it left unchanged or with its outcome known whose
  lineage keeps the document as a source but that runs no `decided_in` from it yet
  (`decision_lineage_links.unlinked`: one keyed read of the decisions' held versions and
  one links read per source, before the run's writes): a decision mined before its links
  were kept, once its document is mined again, or one whose scope link was not sent. A
  run that cannot read which decisions those are, and has link scopes or could not read
  them, sends the set of none of the document's decisions it leaves standing, as that
  would clear the mark of one still to compare, and is refused, so a mining of the same
  revision reads them again. A run with no link scopes has nothing to compare and still
  sends the set of each decision whose lineage it changed. The sets go eight at a time.
- **The cascade** sends the set after it retires, keeps, revives, releases or drops a
  decision, or applies a plan over its versions
  ([a removal, version by version](#a-removal-version-by-version)). When a privacy
  removal reached the decision (by the verdict's cause, an edge's own cause or its
  document's removal), the erase comes first: under the decision's review lease, held
  through the act, the set is sent without the removed sources and with `erase`, which
  deletes every row of a link it leaves out, then the act runs, then the set as the act
  left it. An erase that is not sent (the lease busy, the write failed) leaves the key
  for the next pass, acted on by none, so the key settles only once no link row names
  the removed item.
- **The decision purge** deletes every link row of each purged decision before it marks
  the decision's edges `deleted`, under the review lease of the row the key held before
  its deletes, and keeps a key whose delete failed (the lease busy, the key taken again,
  the write failed) for its next call. It then sends, with `erase`, the set of each
  decision whose `restates` or `revises` link names a purged one, once for all its links
  to the purged keys, without those links, or, for a decision a move took to another
  namespace, with the link naming it there ([path changes](#path-changes)); a holder's
  set that is not sent is logged, and its link names a key no read resolves.
- **`decision.outcome` and a reviewer's correction or accept** send the set of a mined
  decision once they wrote its new version, after the review lease the review held is
  released, so the version's `supersedes` link is in place. The answer waits for no other
  holder of the lease: a set not sent, the lease busy included, is logged and waits for
  the decision's next lineage event.

Links are written once every live server sends and deletes them
(`decision_gates.links_ready`: the versions marks and migration 462) and runs the link
writers (`links_open`). An older build's purge and privacy cascade leave the links of
what they remove, so this build writes none while one serves. No pass sends the sets of
the decisions mined before the gates opened: each gains its links at its next lineage
event, so a document mined only before then lists none of its decisions until it is
mined again or the cascade acts on them. A rollback below migration 462 after links were
written leaves rows behind: a privacy removal that reaches a mined decision while the
fleet reads behind, on the older build or on this one, which then sends no set, leaves
the decision's `decided_in` row naming the removed item, and no later event of the
settled key reaches it. No read resolves that end, and a namespace erasure deletes the
row ([rolling upgrades](rolling-upgrades.md), rule 927).

**Link scopes.** A decision of another link scope, a namespace of the collection's
default answer set ([the default set](answer-sets.md#the-default-set)) whose own default
set lists the collection back, is never placed onto. A default set is an admin's choice
for their own namespace and is stored without a check against the admin's reach, and a
mining has no asker whose reach could bound it, so a namespace is a link scope only when
the admins of both namespaces chose each other: naming another namespace alone brings
none of its decisions into a mining and writes no link into it. The link scopes are read
once a run, before its writes. A candidate the extractor writes as a new decision, or one
of the document's decisions that runs no `decided_in` from it yet, whether the document
is its only source or one of several, is compared, in one more placement call once the
run knows what it does to it, with the extractor's namespace-scope decisions of those
namespaces closest by meaning to it (at most five in all, a decision a person marked
wrong left out; the namespaces searched four at a time): a candidate, or a decision the
run revises or gives a new current version, as it is written, said when its quotes were;
a decision the run leaves standing (unchanged, its outcome known, stated again or given
an earlier version) as its active version stands, said when that version was. A decision
the run flags as contradicted, defers, proposes a change to or leaves to a person is not
compared and sends no set, so its mark stays for a mining that leaves it standing. A
candidate whose label carries a removal a link scope holds, taken from a decision
compared with that scope before, is still compared: comparing passes the same removal
on. A decision there that carries a removal some other namespace than the candidate's
holds is left out before the closest are taken; a removal the candidate's namespace
holds passes nothing on to a row there. The others join the candidate's label one by one
before the model reads them, most similar first, and no label is derived for a decision
past the five shown (`_scope_shown`): a namespace that not every reader of the
candidate's namespace reads would make the label name it, so its decisions are not
shown, and they keep the candidate off no other namespace's. For each namespace shown
the label takes its removal and the candidate's rows carry it, so a link never brings
what the model read there to a reader of the candidate it would not reach, and once that
namespace's reach is removed the candidate needs it too. A decision compared again that
the run does not write after the comparison (left as it is: frozen, or holding an
outcome; or one the document is one of several sources of) takes no such removal: a
namespace whose join would add one its row lacks is left out as well, so it is compared
only with the namespaces whose removals it carries already. One of the document's own
that the run would leave unchanged is compared before that is settled, as its active
version stands, and revised with the removals the comparison passes on. A label that
cannot be derived or kept yet shows the model none of them: the comparison is a label
wait (`RecordReport.label_wait`), the candidate is written, or left as it is, with no
set sent, and the next mining finds it with no `decided_in` from the document and
compares it again. Before every live build keeps a decision's removals, every such
comparison waits ([rolling upgrades](rolling-upgrades.md), rule 930). On a `same` or
`changes` verdict the candidate stays its own decision, with its own source alone, and
the one of the two whose current version was said later (the candidate on a tie) owns a
`restates` or `revises` link to the other (`decision_lineage_write.scope_match`). The
search in the other namespace keeps none of the candidate's words in its trace, and the
link is sent with the owner's whole set once the candidate is written. A comparison that
could not be made (the link scopes unread, a namespace that could not be searched, a
lost model call or an unreadable reply) is deferred as a placement is: a new decision is
left unwritten and a decision compared again keeps its set back, and the run is refused,
so a mining of the same revision compares it. Unread link scopes defer only a candidate
whose label carries no removal. A scope link that is not sent is a refused write of the
run, and the candidate's own set is not sent either: the decision mining worker mines
the document again, and that run finds the decision with no `decided_in` from it and
compares it again. That mark holds only until a set holding the document's `decided_in`
is sent: another document's mining that restates the decision or places a version onto
it, or a cascade act on it, before the document is mined again sends one, and the
decision is then not compared again. A link counts one `loom.decision.lineage` with
outcome `linked` once it is in the set sent.

**Asks to compare again.** A namespace whose decisions a candidate is not shown, as not
every reader of the candidate's namespace reads it, may still be shown the candidate
from its own side: every reader of it may read the candidate's namespace (a namespace of
its default label, or one everyone in the org reads). Its decision mined before the
candidate, and compared then with nothing, would never be linked to the candidate, while
the opposite order links them. So once a run's writes are done, for each decision it
leaves standing whose comparison left such a namespace out, the extractor asks for the
two closest decisions found there (`decision_lineage_write.ask_compare`) whose namespace
may find and be shown the written decision: its row carries no removal another namespace
holds, which that mining's search leaves out, and the label derived from it there names
no namespace. It adds each one's key to the mining row of the document that is its one
source (`loom.decision_mining.compare_keys`), and a mined row turns pending. The
document's next mining, within its source's budget, compares the decision again as one
that runs no `decided_in` from it, as its active version stands, and takes the removals
the comparison passes on; the one of the two said later owns the link. A decision that
mining leaves as it is takes no removal, so it would be shown nothing new and is not
asked for: one with several sources, and one a person or a process stands behind
(pinned, attested, edited, with a recorded outcome, or restored): such a decision, mined
first, stays unlinked to a restatement written later on the other side.

An ask costs a whole mining of the asked document at its revision, billed to its
source's budget: the extraction and support calls of each window, and the placement and
comparison calls of each decision it states. The ask has no similarity floor, as the
comparison has none: the model judges whether two decisions are one. So each decision a
run writes whose comparison left such a namespace out may cost up to two minings there.
A key is cleared once a mining compares its decision. One the mining leaves on the
document without comparing it (the model did not state it again, or the run flagged it,
proposed a change to it or left it to a person) stays for the document's next mining,
at a new revision or another ask, as a mark of a decision whose set was never sent
does. A decision compared at an ask asks nothing in turn, so two scopes never
ask each other again and again. An ask not sent is a refused write of the run, and a
label it cannot derive or keep yet a label wait: either way the candidate sends neither
its scope link nor its set, and the next mining compares it and asks again. A document
no source mines (one `loom decisions extract` ran on), or whose row was skipped or given
up, takes no ask, and a row given up after an ask keeps its keys until its document is
mined at a new revision. Before every live build keeps the asks, none is sent
([rolling upgrades](rolling-upgrades.md), rule 1020).

**Who reads them.** A links read (`knowledge.get` with `links`) serves a decision end
only where the reader reads the decision: in a namespace of the reader's own whose rows
the label scope leaves none out of, for a token not bounded to one user, and while the
extractor's decision row is served (not deleted, tombstoned or marked wrong) and holds an
active record; a version end also needs that version held
(`server/memory/app/decision_ends.py`). The decision is a live node of kind `decision`,
titled with the outcome of the version it names (at most 120 characters; none for a
decision whose row is `high`, as the review queue shows its outcome, so its words are
read only by id, audited), and the owner of its lineage links, so a link is served only
to a reader of the decision and of both its ends. A reader of one of two scopes that
state the same decision sees its own decision alone, and neither the other's quote nor
the link between them. A per-item decision, whose rows live in the mirror of a collection
the reader reads, resolves only once the list of the item it governs from admits the reader
now, shown under the collection at its address there with `access: per_item`
([per-item decisions](#per-item-decisions)). Any other decision of a mirror resolves
nothing, so a link that names one is left out with no count. When the decisions cannot be
read, their links are dropped and `degraded` names `knowledge: decisions_unread`.

**The chain.** `memory.chain` reads the lineage links after its walk over memory edges
(`decision_history.chain_ends`, `server/memory/app/chain.py`). It starts from each node
the walk shows that holds the extractor's mined decision, at that node's hop, once the
start resolves for the reader through `decision_ends` as a link end does: a decision row
of another writer holds no lineage, and costs no link read. It follows `restates`,
`revises` and `supersedes` breadth first up to the request's depth: `why` out of a node,
toward the decision or version said earlier, `impact` into it, toward the one said later,
and `both` each. The seed is followed on each side asked, and any other start on the side
the walk placed it alone: a decision that revises one the seed rests on does not rest on
the seed. A `supersedes` link joins two versions, never the decision, so on the why side
the decision's current version (its active record) is a node one hop past it, with no
edge between them, from which the versions said before it follow. The current version is
placed, and takes its room, only with the first version it replaces: alone it would
repeat its decision. Every link is kept as a links read keeps it
(`item_links_read.node_links` over the scope a links read of the request's namespace
reads, its fan-out included): the reader reads the decision that owns it, and its other
end resolves through `decision_ends`. A decision or version the reader cannot read is no
node, no edge and no count, so `not_shown` counts the walk's keys alone. Each end is a
node keyed by namespace, key and version: a decision of another scope serves its live
rows there, read and labelled as the walk's rows are, and names its `namespace`; a
version serves the decision's mined row with that version's outcome as its text, and
names its `version_id`. A link's sentence names a decision end by its mined row, which
holds the link, not by a newer row of another writer at the key, and the end's node shows
that row: where the key holds more live rows than a node shows, it takes the place of the
oldest of the newer ones. A version's outcome
passes the checks `memory.history` applies to its statement: the versions are read again,
without their sources (`decision_versions_read.versions`), with the key's current life
(`past_time.served_lives`: the head check and the erasure fence, read in the caller's
scope as `history_guard` reads them, the head's `created_at`, and whether a version of
the key is `high`). A version the history does not list (its key hidden, written before
the key's current life began, or not read again) serves no text and no said time. One it
lists serves no text where the key is `high` in any version (the history audits each
statement it serves of such a key, and the chain audits no read), the refusal policy
matches its statement or outcome (a deletion's or an erasure's content refusal) or an
expiry anonymized it (its memory versions at or below the key's newest anonymized one). A
version with no text has a sentence that quotes none. The walk's nodes count against
`MAX_CHAIN_NODES` (200) a direction; the leg's room on each side is 200 less the nodes
both walks placed, and the leg sets `cut` when it stops at it or a node holds a decision
link past those its read kept, read past them together (`holds_more`), never for a read
that held every link of its node. The answer notes every row it serves for the run's
record under the namespace it is stored in, with its label columns: the walk's rows, a
decision end's, the decision row a version is shown on, each version a row's facts are
read from, the older version of a row's id under the other name that cuts it, each writer
record a hypothesis's stated status is served from, each experiment an assessment counts
and the ends of each suggestion. The seed's decision and a version's statement and stamp,
read without them, record their namespace's removal summary ([recording the labelled rows
a run read](labels.md#recording-the-labelled-rows-a-run-read)). Each link a side keeps
notes the row of each item asserting it that is no decision, or a per-item one
(`_asserting_items`), and of its end when that is a per-item one (`_item_rows`), so a
write drawn from the chain carries a labelled document's label set. A cut side tells that
links exist past those it serves, so it notes those rows of every link it read and of each
link found past a node's read, with the row of each such link's other end that is no
decision, or a per-item one (`_item_rows`). A per-item decision's row carries the item it
governs from, so the chain notes it as a read of that item. A failed read of the leg
serves the walk alone and is named `memory.chain: decision_links_unread`.
`decision_history.current_across` names the version said latest among the ends a reader
reads, reading each decision end's active record for its current version's stamp.

## A decision's history

`memory.history` of a decision key answers the decision's versions beside the page's rows
(`server/memory/app/decision_history.py`), on the first page of its whole history only (no
`cursor`, `since` or `until`: the versions are ordered by said time, which a period of
record time does not bound), read with the consistency the page's rows were read with.
The versions come from `decision_versions_read.versions`, one decision for each writer
holding an active record of the key, oldest said first, and a decision is served only when
the newest row the page lists of its writer is a decision row: the head check, the erasure
fence, the retention window and the caller's history scope already decided which rows the
page lists, so a key whose rows they hide answers no version either. Of several writers'
decisions at one key, the history serves the one whose writer's row the page lists first,
the newest. A failed read of the versions serves the rows without them and is named
`decision_history: versions_unread`. A delete closes only a key's active record, so a key
deleted and written again still holds the closed records of its earlier lives, and its
current life has a new memory id: only the records written since its current life began
(the head's `created_at`, which the guard reads with the head and every version of that
life carries) are its versions, so a life a delete ended, or the retention window removed,
lists none, and the versions are named under the memory id of the writer's newest row, the
current life's.

A version's statement is the text its memory row stores: `memory_value` of the version's
whole record, so a version an outcome wrote carries its `Realized:` clause, in the form,
decided or proposed, that the content hash of its newest memory version has. The stage is
on the row's tag, not the record, so a version that holds no memory version takes the
stage of the decision's live row. Each statement goes through the page's two other checks:
the refusal probe the rows take (`past_time.refused_texts`: each text its own probe, all
matched at once by `refusal_store.refused_each`, one batch under Postgres and a few
statements under ClickHouse however many texts match), and the key's anonymized marker,
under which a version whose memory versions are all at or below the anonymized one, or
that holds none and was written before it, serves no statement.

`changed_by` is the actor of the version's first memory version, which the version read
takes with each memory version's content hash. A version that holds none is a closed
record an extractor wrote under one of several actors (`EXTRACTOR_ACTORS`), and the record
stores no actor, so its `changed_by` is empty. `memory_versions` names the
memory versions as decimal strings, each a row's `version_text`. Each version's sources
are its edges, a folded one left out, ordered by said time. The documents they cite go
through one readability and facts read (`decision_trust.cited_documents`): a source in a
namespace the caller does not read serves no title, address or link. A failed facts read
of a namespace leaves its sources their address and chat link, with no title or document
link, and is named `decision_trust: item_facts_unread`; a failed read of the namespaces
the caller reads serves no title, address or link for any source, and is named
`decision_history: source_reach_unread`. The speaker, said time, offset and the recording
file the offset counts from are the edge's own copy and follow the decision; a version a
person erasure scrubbed serves no speaker.

A decision row with a `high` version is audited as its rows are: every served statement
adds a `memory.sensitive_read` subject (`decision_history.audit_subjects`), one for each
memory version that holds it and that the page's rows did not already name, and one by
record id (`version_id`) for a version that holds no memory version. A version whose
statement is withheld adds none. Each subject carries the label of the decision's row the
page lists (`audit_label.subject_field`), as the subjects of the page's rows do, so the
audit row is listed only to a reader that row's label admits.

Past a reply budget the transport cuts the page's oldest rows first, then the decision's
newest versions (`memory.history`'s reply shape), so a small budget keeps the versions
over the rows, and a first version too long alone is clipped in its `statement`. `limit`
bounds the rows, not the versions. The cut's continuation and `next_cursor` read on below
the last row kept (`curation.history_resume`); a cut that kept no row reads the rows from
the newest, whose first is the decision's current text, since a page with a cursor lists
no versions.

## Storage and rolling upgrades

The table is in ClickHouse under both memory authorities. The extractor's edge writes and
reads, the worker and the erasure steps run on build N only; a build N-1 neither reads
nor writes the table, and the worker backfills the rows N-1 mined
([rolling upgrades](rolling-upgrades.md), rule 296). `loom.document_removals` is in
ClickHouse under both authorities; the removal records, the document purge and the purge
window are N's (rule 311). The cascade, the deleted list and the decisions a restore
brings back are N's (rule 320). `supersedes` and the resting documents of an answer are N's
(rule 368). The version columns, the proposals table, the record keys and the people tags
are N's (rule 537); placement, folding, the `email` and `issue` origins and the cascade's
judgment version by version wait for every live server to keep one record per mined
decision (rule 923). The class a proposal stores is N's: a proposal N-1 stores holds
none, and N accepts it with the decision's class alone, reading a pull request's
statement as `external` (rule 1017). Per-item decisions, their keys and their reads are
N's (rule 1059). A purged decision's recorded label is N's: an edge N-1 writes or rewrites
records none, and N counts it only for a caller whose scope leaves no row of the
namespace out (rule 1358). The purge of what a purge of the namespace's name alone left in
the derived shadow is N's (rule 1448). The lineage worker's judgment of a row a move stored
back under the namespace's name in place of the move's tombstone there, and the `deleted`
edges a purge under an erasure cause writes where it keeps a row there, which the pass
deletes once the row is gone, are N's (rule 1480), and so is the purge of what a purge of
the namespace's name alone under the erasure cause left in the derived shadow, found by the
erasure's records (rule 1507).
