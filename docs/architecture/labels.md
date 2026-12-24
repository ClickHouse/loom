# Labels

A row written from reads of other namespaces is a row a reader of its own namespace may
not be entitled to. A label says what a reader must hold to read such a row: the
namespaces it was derived from, each under the incarnation it was read in, and the people
whose own reads it holds. This page describes the storage, the names, the read-side
guards and how a write's label is computed. No op stores a label yet: a write whose label
names a namespace is refused ([computing a write's label](#computing-a-writes-label)), so
every stored row carries the unlabelled defaults, and the gate refuses a namespace whose
settings name a default label to every caller (`server/core/label_scope.py`,
`server/auth/namespace_labels.py`).

## Derived namespaces

A labelled row is stored in its target's derived shadow, `<namespace>~derived`
(`naming.shadow_of`, `is_shadow`, `target_of` in `server/core/naming.py`). Every name that
ends in `~derived` after at least one character is reserved, so the shadow of an older name
that holds a `~` is reserved too, as mirror (`acl-<24 hex>`) and code store (`crs-<24 hex>`)
names are: no request, token, grant or registration may name one
(`naming.RESERVED_REFUSED`), and the default namespace setting refuses one. The gate
refuses a request that names one with that refusal before any grant is read, and an
org-wide read or export leaves shadows out (`naming.reserved_name_sql`). A model endpoint
treats a shadow as restricted, whatever the directory says
(`server/llm/endpoint_posture.py`).

A shadow sorts apart from its target by its namespace, so no label column joins a sort key
and a namespace's scan never reaches its shadow's key range. Org-wide reads leave shadows
out through `naming.not_reserved_sql`.

## Columns

| Column             | Type            | Default | Meaning                                                                                |
| ------------------ | --------------- | ------- | -------------------------------------------------------------------------------------- |
| `input_namespaces` | `Array(String)` | `[]`    | the sorted entries a reader must hold: `<namespace>#<incarnation>` or `user:<subject>` |
| `label_set_id`     | `UInt64`        | `0`     | the id of that set of entries in `label_sets`; `0` is an unlabelled row                |
| `reach_removed`    | `Array(String)` | `[]`    | the removals the row carries, `<namespace>#<incarnation>:<rule>`                       |
| `derived_from_run` | `String`        | `''`    | the run the row was derived in                                                         |

The head tables carry all four (`label_scope.LABELLED_TABLES`): `documents`, `memory`,
`memory_records`, `conversations`, `session_briefs`, `skills`, `knowledge_reports` and
`working_memory`. A table whose rows a read takes without their head carries
`label_set_id` and `reach_removed` (`label_scope.DEPENDENT_TABLES`): `chunks`,
`chunk_ivf` (the coded copy of chunk vectors), `memory_embeddings`, `memory_chunks`,
`conversation_embeddings` and `memory_record_fields`. The version histories `memory_versions`,
`memory_record_versions` and `session_brief_revisions` carry the head columns their views
copy (`label_scope.LABELLED_HISTORY`).

Every other table the erasure census knows as holding content is listed in
`label_scope.UNLABELLED_TABLES` with the reason it needs no label: promoted copies, the
graph index copies `chunk_vectors` and `memory_vectors` (each candidate is read again on
its base row, and no shadow is indexed), the code index, ledgers, caches and the parts of
a document read through it, among others. `tests/unit/test_label_table_census.py` fails
for a content table in none of the three, and for a labelled table whose columns
`schemas/schema.sql` lacks.

Under the Postgres memory authority, the `row` of `memory_current` and of
`knowledge_heads` holds the fields in its `jsonb`, and `working_memory` holds them as
columns. A Postgres `knowledge_reports` head holds none: an update there leaves the
columns it does not name as they are stored.

### Every rewrite carries them

A version row is written over the row it replaces, and every builder carries the four
columns from that row: memory versions and revisions; embeddings from their memory row,
for `memory.set`, `memory.bulk_set` and a published revision alike
(`rows.search_document_row`); documents (`STICKY_COLUMNS`); chunks from the document head
they are cut from; set chunks from the memory row the write committed; record closes and
restamps, with the restamped field rows; session briefs; report versions; and
working-memory blocks, including the blocks the first boot under the Postgres authority
copies. A row with a new key takes the defaults, but a document written with `moved_from`
takes the label of the document it replaces, which is in the same org and namespace. A
build that knows the columns therefore keeps a label a later build wrote through its own
appends, replacements and deletes.

The memory snapshot carries no label. `namespace.snapshot` of a namespace that holds a
memory with a label or a removal refuses with 409 `PRECONDITION_FAILED`
(`reason: "labels_not_in_release"`) and exports nothing, so no restore writes such a row
back without its label. An instance export refuses the same way for a memory or a document
that carries one (`instance_export.refuse_labelled`), and removes what it wrote: the bundle
carries no label either. Nor does it carry label settings: an export that selects a
namespace whose settings differ from the defaults refuses before it writes anything
(`instance_export.refuse_label_settings`), or the target would serve a namespace with a
default label to every reader. The head-state hash leaves the columns out, so it reads the
same on builds with and without them.

## Label state

| Table                      | Key                                                      | Holds                                                                                                   |
| -------------------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `label_sets`               | `(org, namespace, label_set_id)`                         | a shadow's sets: the entries each set id stands for                                                     |
| `label_removals`           | `(org, namespace, removed_namespace, incarnation, rule)` | the removal entries a target's rows carry, one row each                                                 |
| `namespace_incarnations`   | `(org, namespace)`                                       | each erased namespace's incarnation, `0` for a namespace never erased                                   |
| `namespace_label_settings` | `(org, namespace)`                                       | a namespace's `default_label`, the bots a working namespace works for, who may declassify, two switches |

`label_sets` and `label_removals` have Postgres twins with the same keys. The last two
hold no content. All four are `ReplacingMergeTree(version)`; the
[storage layout](storage-layout.md#the-clickhouse-tables) places them.

`run_reads` holds each namespace a run's content reads served, with its incarnation, and
the people the run read as or for: what a write of the run is to be labelled from. It is
a `MergeTree` with a Postgres twin, its rows expire after `run_reads_retention_days`, and
it holds no content ([run reads](../features/runs.md#run-reads-and-parent-runs)). Nothing
is written to it until every live replica runs its migration. The first process to find
that creates the control key `run_reads:gate_opened` (`server/core/control_state.py`),
which nothing deletes. A process started later reads it: while that process cannot read
the fleet, it refuses a bot that can write when the key is held or cannot be read, rather
than serve the bot a read that goes unrecorded.

`namespace_labels` keeps one value per org that holds every settings row, cached as the
grant cache keeps an org's groups (`grant_cache.org_value` under the kind `labels`). A
settings write moves that watermark, so every process reads the org's settings again; the
gate reads only that value. An erasure adds an incarnation row for good, so that table
grows with every name an org ever erased: `namespace_labels.facts` reads the incarnations
of the names it is asked about by key, beside the cached settings, and no cache holds them.
A read that fails, or an org with more than `namespace_labels.ROWS_MAX` settings rows,
refuses the request with 503 `label_state_unavailable` (`retry_after_s` 5): no request is
served as if no namespace had a setting. Both writes are quorum inserts
(`ch.quorum_writes`), and both reads see every write acknowledged before them
(`ch.sequential_reads`).

The label state lives in ClickHouse alone, under the Postgres memory authority too. Every
gate check that names a namespace reads it, so once `grant_cache_ttl_seconds` passes with
ClickHouse unreachable, such a check answers 503 `label_state_unavailable`, the point reads
and writes Postgres serves included. A check of the org's own rows (`-`) or of every
namespace (`*`) reads nothing ([storage authority](storage-authority.md#failure)).

## A namespace with a default label

This build applies no label, so a namespace whose settings name a default label is
refused to every read:

- The gate's last step, `namespace_labels.filter_reach` at the end of
  `authz._check_authorized_claims`, refuses it to every caller in the words of a name the
  caller's claim does not cover, and with auth off as a namespace it cannot access. An org
  admin, a platform admin and a caller with auth off get an empty answer for a name that
  does not exist, so to them the refusal differs from that answer; neither serves
  content. Every request form passes through it: `check_authorized`, `row_reach`,
  `row_in_scope` and the cached gate. With auth off the op gate checks no claim or grant,
  so it takes the label step alone (`gates.authorize`).
  The op gate's fallbacks, an agent's own namespace, an owner completing a registration
  and a repository member's write, never admit it: the caller's own check can refuse
  before the label step runs, so the op gate takes that step again before any fallback
  (`member_writes.authorize_op`).
- An org-wide read leaves it out of its namespaces (`context.every_namespace_scope`, and
  the org scope with auth off), and so does the caller's fan-out over its own namespaces,
  `all_mine` searches and `namespace.list_mine` included (`context.resolve_my_namespaces`,
  collections and auth off too).
- `namespace.list`, `admin.users` and the unread sources an erasure's status names leave
  it out by name (`context.listing_hidden_from`). `erasure.export` leaves its rows out by
  name, with auth off too, and so does the audit log's list of the erasure rows under `-`
  (`context.org_wide_hidden_names`); the gate refuses a signed-in export of it by name.
- A copy rule from it stands as restricted, before any grant is read
  (`copy_rule_standing`).

`authz.claims_reach`, which decides an authority Loom keeps for an owner rather than a
read, does not take the label step. Neither does an erasure's own check: an org admin may
erase the namespace.

## Reading labelled rows

A read of a labelled or dependent table takes its whole namespace condition from
`label_scope`: `where` (ClickHouse), `where_pg` (Postgres), or `admits` for a row a keyed
read already fetched (`admits_row` and `kept_rows` under the request's scope of the
namespace it read). An org-wide read asks `context.resolve_org_scope(labelled=True)`,
which holds the same condition in place of its namespace term, and `key`, the filter over
the names alone for a statement that holds no label column.

The condition starts from the namespaces the gate authorized for the request. A removal
entry lapses once its rule no longer holds (`label_scope.lapsed`): the target's default
label left the removed namespace, the namespace is no longer granted to the public or to
everyone in the org, the target became reachable by the public, or the namespace was
erased since the entry was written. A caller holds a lapsed entry only when the gate
admits it to the removed namespace now (`authz.row_reach`) at the incarnation the entry
names. For each target with lapsed entries the caller does not hold, the condition adds
`NOT hasAny(reach_removed, [...])`; with none, it is the plain filter (`namespace = ...`
for one namespace, `namespace IN [...]` for several, every name but the reserved ones for
an org-wide read), so a read in an org with no removal entry tests no label column, and a
read that selects the label columns only to test them selects none
(`LabelScope.reads_labels`). A read of whole rows selects them as it selects every other
column and tests none: a namespace snapshot copies each row whole, so a restore keeps a
hidden row hidden; the report queue reads every column of a report but its search
reference; and a keyed read selects the row it then judges with `admits`. One read selects
a label column to decide what it derives: the rows a hypothesis's status is derived from
(`reads.kind_heads`, `kind_heads_for_write`) carry their `reach_removed`, since whether an
experiment counts for a row compares the entries both carry (`record_kinds.assesses`), so
the status is the same whoever reads it.

`namespace_labels.request_scope`, the loader boot installs, computes this once per request
and set of namespaces from one cached read per org of `label_removals` (the grant cache
kind `label_removals`). Where entries of those namespaces lapsed, it reads their label
state and the grants to everyone once for every target together, and asks the gate once
per removed namespace. A read that fails, or one that finds more than `label_removals_max`
entries, fails closed: the condition becomes `empty(reach_removed)`, hiding every row that
carries any entry. It also leaves rows of every namespace out, so a document search scans
every vector index namespace of that org, for every reader, until the entries can be read
again. A failed read is logged once until a read succeeds, and tried again a watermark
poll interval later rather than on every request. A request with no caller (a worker, auth
off) has no reader to hide a row from and reads the plain filter; so does a process with
no loader, such as the CLI. A serving replica reports not ready until the loader is
installed.

The condition applies after version resolution: in the `WHERE` of a `FINAL` read, beside a
head test that keeps each identity's newest version by its 128-bit hash (the fact leg,
`fact_sql.head_rows_sql`), at the outer level of an `argMax` read, or on the rows a keyed
read returns. `chunks` is append-only and filtered on its liveness predicate, so its
condition goes in the `WHERE`. `chunk_terms` and `chunk_vectors` hold no label columns. When
the condition leaves rows of the request's namespaces out, the postings ranking takes it
through a key set of `chunks` before it ranks, and a vector index namespace whose rows it
leaves out is scanned rather than read through its graph. The search reports that namespace
under the `filtered` reason a withheld copy takes, so a reader cannot tell hidden rows from
one. Every other candidate is re-read on `chunks` under the condition, and so is each chunk
a page of a search parked: one hidden since the first call counts as `changed_since_page`. A
keyed read of a document head applies `admits` to the row it returns, and a read of heads
without text (`documents.revision_heads`, `admitted_heads`, `document_reads.document_heads`)
leaves out a head the condition hides, so a hidden document answers as missing, at every
time, and none of its drafts is served or counted. A count or list of open drafts judges
each draft against every head, and leaves out the drafts at an address whose newest row the
condition hides. An org-wide read never serves a shadow row; a member reads a labelled row
by naming its namespace. A result kept for later requests, such as a repository's document
listing, is kept and served only while the request reads the plain filter
(`LabelScope.plain`), so one reader's rows never serve another. A count kept once per
namespace for all its readers, such as the document sets of a catalogue card, counts only
rows that carry no entry. A write that rewrites rows it already holds, or that refuses or
scrubs by rows a plain read found, reads every row, so each rewrite carries the row's label
columns and no refusal is skipped; so do a write's draft limits and its check that a row
every reader of the namespace reads cites no one user's document.

A keyed or by-id memory read without a time field takes the condition the same way.
`get_by_key` and `get_by_id` name the namespaces alone (`key_sql`) in the `PREWHERE` and
the whole condition in the `WHERE` after `FINAL`; a fetch by exact `(memory_id, version)`
after a locate names the namespaces alone, since the located versions already passed the
condition. A read that resolves versions with `argMax` tests the condition in its
`HAVING`, and selects the newest version's label columns under their own names only while
the condition reads them (`LabelScope.reads_labels`), so a scope with nothing to leave out
renders no label column. A statement kept as text marks those label columns
`/*newest_label*/` (`/*newest_label:newest*/` for a group's row with the greatest
`newest`), and a select list whose outer level tests the condition marks the row's own
label columns `/*label_columns*/`; `label_scope.fill` renders both along with the
condition's own places (below).

A history, and the version chain `memory.backlinks` lists, reads each version under the
condition, so a hidden version is absent from it; a decision record's history does too,
and the decision extractors, which continue a record, read every version
(`held_decision_record_history`). A read at another time (`as_of` or `known_as_of`, as
`memory.get`, `memory.get_by_id` and `memory.list` take them) reads the version history
(`server.memory.store.past_time`) under the condition too, as the list below describes.

A Postgres head read puts `where_pg` beside its other terms, the search reads of the heads
(`live_versions`, `chunk_heads`, `parent_heads`, `duplicate_status`, `usage_rows`)
included; a read that loads heads by id or by key and filters them in Python
(`heads_by_ids`, the conflict check's peer heads) applies `admits` to each head.
`live_heads` judges the heads of the namespaces it is given under their scope: in the
`WHERE` of the Postgres heads, and with `admits` after ClickHouse resolves each key's head
in the namespaces `key_sql` names. Read for every namespace, as an id's holders are, it
leaves out every shadow's head, since an org-wide read serves no shadow row. It reads the
other heads' label columns and judges each by its own namespace's scope only while the
request's org-wide scope leaves rows out; otherwise that one scope keeps them all, so a
caller with nothing to leave out in its org sends no label column and loads no other
scope.

The conflict check, the dedupe reads and the pinned-peer statement take the condition
too, so a write is judged only against the rows its caller may read, and a hidden row
reads as absent to the request; a dedupe read of the rows a search pooled, or of the ids
they name, scopes each namespace by its target. A `memory.bulk_set` entry folds into a
keeper of its bytes only when the caller may read the keeper's newest version
(`bulk_set._bulk_identity_dupes`, and `admits` on the Postgres keepers' heads), and only
into a row of the batch's own namespace, where the entry is reinforced. A write by key that
first lists the key's live rows (`memory.update`, `memory.amend`,
`memory.apply_everywhere`) lists them under the condition, as its read by id does, so a
hidden row makes no key ambiguous. `memory.conflicts` and `memory.proposals` name no
conflicting peer the caller may not read, not even by its id, under any read scope
(`conflicts.ids_in_scope`), and `memory.conflicts` says that one was left out
(`conflict_with_hidden`); `memory.dedup_list` names no canonical the caller may not read.

A write that goes above a key's head, or whose refusals guard live data, reads the head
with `get_by_key_for_write`, which leaves no row out. `memory.set` and its pin land above
a head their caller cannot read under either authority, as `memory.bulk_set` does: the new
version keeps the head's memory_id and label columns. Such a head restates no value, in a
set or in a batch entry, so its lock refuses every value, the head's own included, and its
pin every write that does not pin. A refusal over it (`label_scope.hides`) names none of
its lock's reason, locker or expiry, nor its author or kind. Its pin's refusal, and the
423 of a lock that lets a value through, name the head's id, which the write that lands
above the head answers too; a lock that refuses every value lets no write land, so its 423
names no id. A set's `if_match_sha256` holds over such a head for no hash, `absent`
included: the 409 says that no precondition holds over a row the caller cannot read, and
its empty `current_sha256` is no hash to retry with. The read of the pinned row that holds
a write's key under any agent or session (`conflict_candidates.pinned_key_holders`) leaves
no row out either: one the caller may not read refuses the write, its own text included,
and its refusal names no id, since no write lands above that row.

The chunks of a long value carry the new version's label columns, and the set's check
that the key's head still serves them reads every row. A redaction refuses the live
version and honours a lock whatever its caller may read, and its 423 over a hidden head
names no lock details; a consolidation never writes its summary over a live row it did not
merge. A write reads the ids it holds and rewrites with `heads_by_ids_for_write`: so do
a proposal's accept, which reads the peers its `conflict_with` names
(`capture_review.peer_heads`), the restatement probe of the rows a write retired, and a
decision review's status, edge and projection writes. An accept therefore lands
`conflicted` beside a live peer, and supersedes or flags it, whoever decides; the
proposals listing counts such a peer in `replaces_total` and `flagged_total` and names
only those its caller may read.

A hypothesis's status is the namespace's, so its recompute reads every row at its keys and
at its experiments' keys (`kind_heads_for_write`), and the status a write sets does not
depend on what its caller may read. An experiment counts for a hypothesis row only when it
carries no removal entry the row does not (`record_kinds.assesses`), so every reader of the
row can read the experiment its status names, and the write answers only the status of
rows its caller may read.

A memory search computes the scope of each namespace it reads once
(`retrieval.label.labelled`, held as `SearchQuery.label`), and every leg renders that one
scope: `search_sql.names_sql` where the leg resolves versions, `search_sql.names_key_sql`
in a `PREWHERE` and in a statement that serves no row of its own: a key set (the parent
keys a date join reads, key match's pre-check) or an idf count. A leg given a query whose
scope was never loaded raises while the loader is installed, so a caller that skips
`labelled` fails instead of reading the plain filter; a leg given a scope loaded for
another namespace raises too. The chunk leg's first stage reads `memory_chunks` without
`FINAL` and carries the condition; its second stage re-reads each candidate under `FINAL`
with it, so a chunk whose newest version is hidden is not served. A chunk whose parent
memory the condition hides is left out with the parent. The query-spelling roll-up counts
every row of a namespace, so a search reads it only while its scope leaves no row of the
namespace out (`LabelScope.narrows`); otherwise it counts the rows it may read.

A read that resolves no versions (the agent list) skips `FINAL` only while the condition
names the namespaces alone; once it reads a label column (`LabelScope.reads_labels`) the
read merges versions first. A cache of a read's answer keys on the scope beside the read's
arguments (`LabelScope.cache_key`): a grant change moves the scope and leaves the rows and
their namespace version as they were, so one reader's `memory.list` counts, query spellings
or code search directories are never served to another. A search document carries its memory
row's label set and removals, which the search legs test on the document.

`label_scope.terms` gives a read both forms of one scope: the whole condition for the
rows it serves and the names alone for the tables beside them that hold no label column
(ledgers, projections, parses, the graph tables), and for a read before version
resolution. A statement kept as a constant marks the places instead: `/*label*/` for the
whole condition and `/*key*/` for the names alone (`/*label:m*/` over the alias `m`).
`label_scope.fill` renders a scope the read already holds into those places, and
`label_scope.filled` computes the request's scope first.

A statement that only names keys or ids, which the read then fetches again under the whole
condition, reads the names alone, and so does a guard that withholds: the `high` and
redaction checks and an edge's support check read every version of the rows a read names,
a hidden one too, since a guard that skipped a hidden version would serve what it
withholds. `reads.rows_at_keys` takes its scope as an argument: a read that serves passes
the request's, and a write passes the plain filter of the namespace it rewrites
(`label_scope.every_row`).

The other labelled tables follow the same placement:

- `conversations` is append-only, so a turn's condition applies to each row. A turn the
  condition hides reads as deleted in a session's numbering, so a window and a hit's ref
  number the same turns. The saved-state projection (`conversation_states`) and the
  presence checks that only decide which source serves a session read the names alone.
  `conversation_embeddings` takes the condition after `FINAL`. Compaction summarizes only
  the turns the condition admits: the summary row carries no label, so a hidden turn stays
  live and verbatim.
- A record query takes the condition on each record after `FINAL`, and reads its field
  rows by the names alone. A query at a past record bound applies it to the version at
  the bound, so a hidden one is absent, and a record history to each version. About a
  world time it applies to the record that applied, once it is chosen, so a hidden record
  hides its key instead of bringing back the record it superseded. The decision reads
  serve a record's writer's row beside it (`kind_records.writer_heads`) only when the
  condition admits the row, so a record whose writer's row is hidden reads as headless,
  as one whose row is gone. A record write reads that row whatever its label
  (`held_writer_heads`).
- A Postgres record head holds no label column. Its record is a typed copy of its
  writer's memory row at the key, so the head reads that serve (`pg_records.kind_heads`,
  `writer_records`, `heads_of_pairs`) leave out a head whose writer's `memory_current`
  head carries an entry the request does not hold. A write reads every head
  (`live_writer_head`).
- The session brief listing takes each brief's newest version, then the condition on it;
  a get, a delete and a close read a hidden brief as missing. A save reads the newest
  version whatever the caller may see (`held_current`), so it continues the revision
  count and carries the label columns. A revision row is a version of its brief, so a get
  by revision, the revision count, the branches a brief names and the listing's branch
  filter take the whole condition on each revision: a hidden revision is not served,
  counted or named by its branch. The last delete is found by the names alone, so even a
  hidden delete ends the revisions before it.
- The skill reads that serve read a skill's acts by the names alone and, before they fold
  them, leave out every act of a skill one act of which the condition hides, so such a
  skill reads as missing: leaving out only a hidden delete or a hidden newest publish
  would let an older version serve. The read of each skill's last acts, which reads a few
  acts of each skill, leaves out in its statement each skill that holds a hidden act,
  whichever act that is. A save, a decision and a delete read every act
  (`held_namespace_acts`, `held_skill_acts`), since a skill's next act number counts them
  all.
- The ClickHouse report reads that serve take the condition after `FINAL`. `latest` is
  shared with the writes and reads every report; `report_refs.served_report` applies
  `admits` to the one report a get serves. A Postgres report head holds no label column,
  so there is nothing to test there.
- A working-memory get applies `admits` to the block's newest row, which the writes share;
  a render and the scratchpad reads take the condition after `FINAL`. The Postgres blocks
  hold the label columns as columns, and their reads apply `admits` after the fetch: a
  hidden block reads as missing and takes a place of the read's limit.
- A read at a past record time, the change feed and the upstream reads judge the version
  that decides by its own label columns, so a hidden version reads as absent where it
  decides, one withheld for its unstated start too. A hidden delete below a readable head
  answers as the delete it is, with no value: neither brings back the version before it. A
  hidden head drops its key: the past-time reads and the history read each key's head
  under the whole condition, so a key whose head is hidden answers as one that never
  existed at every bound, a bound where a readable older version decides included, and the
  history serves none of its versions. A read at a bound reads a key's versions by the
  names alone, with their label columns, and judges the version at the bound
  (`app.past_time.judge`); a holder's version at the bound is judged where it is resolved,
  so another identity's version answers. The change feed judges the two versions a change
  compares and counts only the versions the condition admits. The upstream ladder ends a
  key's list above its first hidden version, which then reads as cut, and selects and
  judges the label columns only while the condition reads them. Under the Postgres
  authority the heads the ladder is checked against are read by the names alone and judged
  by their label fields (`upstream_reads.pg_head_versions`): an identity whose head is
  hidden reads as cut with no version, never as lagging, even while the history holds only
  an older, readable version. A statement that only names keys or versions, or reads a
  fact of a key's whole history (its newest version, whether any version is `high`), reads
  the names alone, and the text of a version is read again under the whole condition.
- A Postgres document head (`knowledge_heads`) serves text only through a keyed read that
  applies `admits` to the head it fetched (`section_slice`) or that pairs it with the
  `documents` rows the caller then filters. The head lists, revisions, hashes and serving
  states hold no content, and the source-mirror reads rewrite the heads they hold.
- A namespace snapshot, the evidence export and the run manifest read only the rows the
  condition admits: an export holds what its caller may read. The analytics export is an
  operator's command with no caller to hide a row from: it counts each namespace's live
  memories and holds no content.

`tests/unit/test_label_scope_reads.py` fails for a function that reads a labelled or
dependent table without the condition and is not listed in its `LABEL_SCOPE_EXEMPT` with a
reason, for a converted read that keeps a namespace term of its own, and for a function
that takes `label_scope.every_row` without its reason in `PLAIN_SCOPE` or builds a `LabelScope`
by hand.

## Computing a write's label

`memory.set`, `memory.pin` and `knowledge.upsert` compute each write's label once, in the
op's wire handler, before any lock or retry (`server/memory/app/labels.py`, with the pure
rules in `server/memory/domain/labels.py`). Internal callers of the same write paths
compute none. The label is gathered from:

- for a bot, the reads of the request's run and the runs it continues, when the run is in
  the bot's family; when that record holds no read, the reads of the bot's token run for
  the write's delegator and audience. A person's runs are not read: the person's own
  reach stands in for them;
- the run the write cites in `derived_from_run`, once the writer may cite it: a run of its
  own family, or of a bot that names the writer its companion writer, begun within
  `LOOM_RUN_READS_RETENTION_DAYS`. Any other run is refused 422 `derivation_unknown`, with
  one body for every case;
- each `derived_from` item the writer reads (`memory:<namespace>/<key>` or
  `knowledge:<namespace>/<source_uri>` on the memory writes, a source document on
  `knowledge.upsert`): its namespace, the namespaces that namespace's default label names,
  and the entries and removals of the item's own label. An item the writer may not read
  adds what a missing one does: nothing. An item named twice is read once, the items of
  one namespace are read together, by their namespace and label columns alone, and
  `knowledge.upsert` refuses a list longer than `knowledge_derived_from_max` before reading
  any of it. A document is read at its live head, whatever revision the write names:
  documents keep no label per revision, so the head's is the one label Loom holds for the
  address, and a deleted source, which `knowledge.get` no longer serves, adds nothing. An
  address left out only because what its namespace withholds could not be read refuses
  the write, as an item that cannot be read does;
- the namespaces `labels` names, with those their default labels name when the writer
  reads the namespace. One it does not read adds only itself, and no removal drops it, so
  neither a refusal nor the width says what its settings or grants hold. `labels: []`
  declares content from outside Loom.

Before any of it is read, `@me` in `labels` or `derived_from` is read as the writer's
personal collection, as the write paths read it, and refused 422 `label_alias` from a
writer that has none. A shadow name is refused 422 `label_shadow`, and a name that starts
with `user:`, the prefix of a person's label entry, 422 `label_person`.

The removals then drop what every reader of the target reaches anyway, each kept as a
removal entry (`<entry>:<rule>`): the target itself, a person's own personal collection,
the target's default label (`default_label`), what the public reaches (`public`), and,
when the public does not reach the target, what everyone in the org reaches (`everyone`,
or `org_readable` for org-readable code).

The first refusal that applies answers, 422 `VALIDATION_FAILED` with its `reason` and the
`namespaces` it names, at most 64 of them, its message counting the rest:

| Reason                | When                                                                                                                                                                      |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `derived_from_mirror` | The label would name an access mirror, whose items each have their own readers                                                                                            |
| `label_too_wide`      | More than `LOOM_WRITE_LABEL_MAX_NAMESPACES` (16) namespaces remain after the removals (`cause: width`), or a run's record holds more reads than one label reads (`reads`) |
| `derivation_required` | A bot's write declares nothing and its runs recorded no read, or declares `labels: []` after reading other namespaces, which the body names                               |

A bot's write that declares nothing and read nothing is stored without a label instead
on a stable op (`memory.set`), and on every op until every live replica records runs'
reads (`run_reads.gate`): until then no read is recorded, so an empty record proves
nothing. Such a write answers `label_checked: false` with `label_unchecked_reason:
"derivation_required"`, and once stored is counted (`loom.write.derivation_missing`).
`labels: []` after a recorded read stays refused on every op. A record, label state,
grant or item that cannot be read refuses the write 503 `BACKEND_UNAVAILABLE` with reason
`derivation_pending`, retryable after 5 seconds.

For a bot, the label reads one statement for each level of its run's chain and one for its
token run, without the run's begin row or incomplete markers. The heads of the items of
each namespace the write cites are read together, eight namespaces at a time, as decision
statements. The incarnations of the namespaces `labels` declares and of the cited items'
namespaces are read in one statement, and one more only when a default label names a
namespace outside them. The target's default label and the grants to everyone in the org
come from the org's cached values.

No labelled row is stored yet: a write whose label still names a namespace is refused 422
`label_too_wide` with `cause: unstored` and `limit: 0`, not retryable, after every other
refusal. A write whose label is empty is stored as before and answers `label_checked:
true`. The audit row of a stored write (`memory.set`'s receipt, and one `knowledge.upsert`
row per stored upsert) carries the writer rule and kind, `label_checked`, the declaration
(`external` for content from outside Loom) and the cited run, with the `derived_from`
references the write sent (`@me` read as the namespace), never content.

MCP lists `labels` on the memory writes and hides `derived_from`, `derived_from_run` and
`derived_from_complete`; the coding listing, at its ceiling, leaves out `labels` too, and a
call that sends it is still served. There `memory.set` stores a bot's undeclared write
that read nothing unchecked, and the one refusal that names `labels` answers a call that
sent it. Over MCP the `derivation_required` refusal names only `labels`.
`derived_from_complete` is refused 422 `declares_derivation_required`: no build yet
computes a label from the declaration alone.

## Erasure

A namespace erasure names each namespace's shadow beside it (`saga_steps.erased_scope`),
so every namespace step and census count reaches the shadow's rows. Its first step,
`namespace_incarnations.bump`, records each named namespace's new incarnation: the second
the erasure was recorded times 10^9, also the row's version, so a resumed run writes the
same row and a replayed older erasure never takes a newer one back. A label entry of an
earlier incarnation is then held by no reader, whatever later steps leave. The erasure
ledger records whole seconds, so two erasures of one name recorded in the same second
share an incarnation: a label entry written between them is still held after the second.
`label_state.delete` deletes the namespaces' label sets and removal entries and the named
namespaces' label settings, so a later owner of the name inherits none;
`pg_label_state.delete` deletes the Postgres twins. A user erasure deletes the label sets
that hold the user's person entry, in both stores.

## Rolling upgrades

The migration that adds the columns refuses to run while a namespace whose name ends in
`~derived` is registered or holds live rows (`prechecks.no_shadow_names`): once this build
serves, no request reaches such a namespace, and an erasure of the name before `~derived`
would erase it too ([rolling upgrades](rolling-upgrades.md), rule 671).

During an upgrade a build that does not know the columns writes version rows without
them. No build writes a label yet, so those rows lose nothing. Before any build writes a
label or a default label, every live build carries the columns and reads the settings
(`label_scope.LABEL_READER_MIGRATION`), so an older build refuses a namespace with a
default label instead of serving it.

A build that does not compute write labels names the label fields in `ignored_args`
(`labels`, `derived_from_run`, `derived_from_complete`, and `derived_from` on the memory
writes) and stores the write unlabelled. Its answer has no `label_checked`, so the SDKs
report the fields as not applied (`server/operations/applied_fields.py`).

`ops.capabilities` and `GET /v1/whoami` answer `write_labels: "pending"`: this
deployment labels no write yet.

An op that is not read-only refuses an unknown `dry_run` or `preview_sha256` argument with
422 `UNKNOWN_ARGUMENT`, naming the keys in `ignored_args`, and changes nothing
(`server/transport/arg_check.py`). A client that sends a dry run to a replica that does
not know it gets a refusal, never a real write. A read-only op still serves and reports
the key.

Do not roll back below this release once a row carries `reach_removed` or a setting names
a default label: an older build drops the columns from the rows it rewrites and serves
the namespace ([upgrades](../operations/upgrades.md)).

## Related

- [Sharing](sharing.md): grants, collections and reading for an audience.
- [Storage layout](storage-layout.md), [rolling upgrades](rolling-upgrades.md).
- [Security](security.md): the gate and restricted namespaces.
