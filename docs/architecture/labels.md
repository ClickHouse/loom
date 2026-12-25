# Labels

A row written from reads of other namespaces is a row a reader of its own namespace may
not be entitled to. A label says what a reader must hold to read such a row: the
namespaces it was derived from, each under the incarnation it was read in, and the people
whose own reads it holds. This page describes the storage, the names, the read-side
guards, how a write's label is computed and how a labelled write is stored and served:
in its target's derived shadow, only to a reader who holds every namespace it came from
([storing a labelled write](#storing-a-labelled-write)). A namespace whose settings name a
default label reads as one that does not exist (`server/core/label_scope.py`,
`server/auth/namespace_labels.py`).

## Derived namespaces

A labelled row is stored in its target's derived shadow, `<namespace>~derived`
(`naming.shadow_of`, `is_shadow`, `target_of` in `server/core/naming.py`). The name is
reserved, as mirror (`acl-<24 hex>`) and code store (`crs-<24 hex>`) names are: no
request, token, grant or registration may name one (`naming.RESERVED_REFUSED`), and the
default namespace setting refuses one. The gate refuses a request that names one with
that refusal before any grant is read, and an org-wide read or export leaves shadows out
(`naming.reserved_name_sql`). A model endpoint treats a shadow as restricted, whatever the
directory says (`server/llm/endpoint_posture.py`).

A shadow sorts apart from its target by its namespace, so no label column joins a sort key
and an org-wide or namespace-wide scan never meets a shadow row by accident.

## Columns

| Column             | Type            | Default | Meaning                                                                                                      |
| ------------------ | --------------- | ------- | ------------------------------------------------------------------------------------------------------------ |
| `input_namespaces` | `Array(String)` | `[]`    | the sorted entries a reader must hold: `<namespace>#<incarnation>`, `user:<person>` or `user:<person>/<bot>` |
| `label_set_id`     | `UInt64`        | `0`     | the id of that set of entries in `label_sets`; `0` is an unlabelled row                                      |
| `reach_removed`    | `Array(String)` | `[]`    | the removals the row carries, `<namespace>#<incarnation>:<rule>`                                             |
| `derived_from_run` | `String`        | `''`    | the run the row was derived in                                                                               |

The head tables carry all four (`label_scope.LABELLED_TABLES`): `documents`, `memory`,
`memory_records`, `conversations`, `session_briefs`, `skills`, `knowledge_reports` and
`working_memory`. A table whose rows a read takes without their head carries
`label_set_id` and `reach_removed` (`label_scope.DEPENDENT_TABLES`): `chunks`,
`memory_embeddings`, `memory_chunks`, `conversation_embeddings` and
`memory_record_fields`. The version histories `memory_versions` and
`memory_record_versions` carry the head columns their views copy
(`label_scope.LABELLED_HISTORY`).

A table of rows built from several rows by a worker or a sync step is listed in
`label_scope.DERIVED_TABLES` with how its rows keep their sources' labels (see
[Derived rows](#derived-rows)). Every other table the erasure census knows as holding
content is listed in `label_scope.UNLABELLED_TABLES` with the reason it needs no label:
promoted copies, the graph index copies `chunk_vectors` and `memory_vectors` (each
candidate is read again on its base row, and no shadow is indexed), the code index,
ledgers, caches and the parts of a document read through it, among others.
`tests/unit/test_label_table_census.py` fails for a content table in none of the four,
and for a labelled table whose columns `schemas/schema.sql` lacks.

Under the Postgres memory authority, the `row` of `memory_current` and of
`knowledge_heads` holds the fields in its `jsonb`, and `working_memory` holds them as
columns. A Postgres `knowledge_reports` head holds none: an update there leaves the
columns it does not name as they are stored.

### Every rewrite carries them

A version row is written over the row it replaces, and every builder carries the four
columns from that row: memory versions and revisions, embeddings from their memory row,
documents (`STICKY_COLUMNS`), chunks from the document head they are cut from, set
chunks, record closes and restamps, session briefs, report versions and working-memory
blocks. A row with a new key takes the defaults. A build that knows the columns therefore
keeps a label a later build wrote through its own appends, replacements and deletes.
The columns are left out of the head-state hash, so it reads the same on builds with and
without them. A namespace snapshot carries a row's entries and removals
([Snapshots, restores and transfers](#snapshots-restores-and-transfers)).

## Label state

| Table                      | Key                                                      | Holds                                                                                                   |
| -------------------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `label_sets`               | `(org, namespace, label_set_id)`                         | a shadow's sets: the entries each set id stands for                                                     |
| `label_removals`           | `(org, namespace, removed_namespace, incarnation, rule)` | the removal entries a target's rows carry, one row each                                                 |
| `label_item_sets`          | `(org, item_set_id, mirror, source_uri)`                 | the items of each [per-item](#per-item-entries) label, one row per set and item                         |
| `namespace_incarnations`   | `(org, namespace)`                                       | each erased namespace's incarnation, `0` for a namespace never erased                                   |
| `namespace_label_settings` | `(org, namespace)`                                       | a namespace's `default_label`, the bots a working namespace works for, who may declassify, two switches |

`label_sets`, `label_removals` and `label_item_sets` have Postgres twins with the same
keys. `namespace_incarnations` and `namespace_label_settings` hold no content.
`label_item_sets` is `ReplacingMergeTree(first_at)` and the others
`ReplacingMergeTree(version)`; the [storage layout](storage-layout.md#the-clickhouse-tables)
places them.

`run_reads` holds what a write's labels are computed from: each namespace a run's content
reads served, with its incarnation, the people the run read as or for, and each mirrored
document those reads served ([per-item reads](#per-item-reads-and-attribution)). It is a
`MergeTree` with a Postgres twin, where the item reads have a table of their own
(`run_read_items`); its rows expire after `run_reads_retention_days`, and it holds no
content ([run reads](../features/runs.md#run-reads-and-parent-runs)).

`namespace_labels` keeps one value per org that holds every settings row and every
incarnation row, cached as the grant cache keeps an org's groups (`grant_cache.org_value`
under the kind `labels`). A settings write or an incarnation change moves that watermark,
so every process reads the org's state again. A read that fails, or that meets
`namespace_labels.ROWS_MAX` rows in either table, refuses the request with 503
`label_state_unavailable` (`retry_after_s` 5): no request is served as if no namespace had
a setting.

## Default label

A namespace's `default_label` names the namespaces every row of it is labelled with: a
request is served the namespace only while it reads each of them too. An org admin sets it
on a namespace with `namespace.register` and on a collection with
`collection.settings_set`. Both ops answer the settings as `label_settings`, and so do
`namespace.get` and the collection list (`label_settings.settings_out`); it is null while
every setting holds its default. The names of the label the caller cannot read are counted
in `default_label_hidden` and never named.

### Setting it

A change of `default_label` or `working_for` answers a dry run first and stores nothing.
Its `label_preview` counts:

- the people who hold a grant on the namespace, directly or through a group (on a
  collection, a grant on it or on a collection above it);
- the people and groups among them who read every namespace of the stored label and not
  every one of the new label (`persons_losing`, `groups_losing`): only a namespace added
  to the label takes reach away;
- the rows the change withholds (`rows_withheld`), the estimated rows of every removal
  entry of the namespace it lapses: those of a namespace taken out of the label, and the
  `everyone` and `org_readable` ones once the change lets the public reach the namespace
  as a working one ([lapsed removals](#lapsed-removals));
- the namespace's admins among the people losing reach, at most 20 by subject, with their
  total, who lose its administration too;
- whether the caller keeps reach (`caller_keeps`), as the gate answers it.

The call has one `preview_sha256` (`settings_preview.sha256`): a call that also changes
the attribution opt-out lists answers one value for both, and the confirm sends it back.
The label part hashes the change with the namespace's grants, its stored label and the
removal entries that would lapse (`widening.decision_hash`), never the counts. A confirm
whose hash no longer matches is refused 409 `PRECONDITION_FAILED` with reason
`preview_changed`, and nothing is stored; a call without the hash answers the dry run
again.

Each refusal comes before any count or write:

- 503 `OVERLOADED` with reason `rollout_incomplete` until every live build reads label
  settings (`label_scope.LABEL_READER_MIGRATION`);
- 403 `AUTH_INSUFFICIENT` unless an org admin changes `default_label` or `working_for`,
  after the namespace's own admin check or the collection's gate;
- 422 `VALIDATION_FAILED`:

| Reason                             | When                                                                                                                                                                   |
| ---------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `label_namespace_unreadable`       | The label names the namespace itself, a reserved name, or a namespace the caller cannot read, in the same words whether it exists or not; only a name added is checked |
| `working_for_needs_default_label`  | `working_for` names a bot while the label is empty                                                                                                                     |
| `working_for_unknown_bot`          | A bot added is not an active bot of the org                                                                                                                            |
| `declassify_group_collection_only` | `declassify_role` names a group on a namespace that is not a collection                                                                                                |
| `declassify_group_without_grant`   | The group holds no grant on the collection                                                                                                                             |

A confirmed change of any label setting is written through the governance journal
(`loom.namespace_label_settings`) and audited as `namespace.label_settings`, with the
fields it changed, before and after, the counts and the preview hash. MCP refuses every
label field at field level with `OP_NOT_ON_MCP`, a dry run's too: the dashboard's
Governance tab and `loom namespace set` carry them.

### Reading a labelled namespace

The gate's last step, `namespace_labels.filter_reach` at the end of
`authz._check_authorized_claims`, admits a namespace with a default label only when the
request holds every namespace the label names: its caller reads each by its own reach
(`authz.claims_reach`), and under a narrowed audience the audience reads it too
(`authz.audience_withholds`). The default labels of those namespaces are not applied in
turn, so a cycle refuses nobody. The caller's own check of each runs once per request
(`namespace_labels.reads_memo`); the audience is asked at every check, since the gate can
check a namespace before it binds the request's audience. A check whose grant could not be
read holds nothing and marks the answer as the server's.

- A caller who does not read one is refused in the words of a namespace that does not
  exist.
- A caller who reads them all while its audience does not is refused as an audience cut
  (`LabelWithheld`), and the namespace is noted as withheld with reason `label`. The
  coverage of `memory.search`, `knowledge.search`, the search fan-out and the context pack
  counts those namespaces under `withheld.label` (`reach.withheld_counts`); a namespace
  the audience alone cuts is not counted, and only marks the legs partly searched.

Every request form passes through the step: `check_authorized`, `row_reach`,
`row_in_scope` and the cached gate. An org-wide read and `collection.list` leave out each
labelled namespace the request does not hold (`namespace_labels.hidden_names`), and a
label set that names a labelled namespace is held only with that namespace's label
(`_admission`). A copy rule from a labelled namespace is judged as any other, since its
copies carry the label. With auth off every namespace is read, so the step admits each one
and reads no label state.

`authz.claims_reach`, which decides an authority Loom keeps for an owner rather than a
read, does not take the label step.

A namespace taken out of the label leaves the removal entries its rows carry in place.
They lapse at read (`label_scope.lapsed`), so a reader who does not read the removed
namespace now is no longer served those rows ([reading labelled rows](#reading-labelled-rows)).

## Working for

`working_for` names the registered bots a working namespace works for: such a namespace is
read, for those bots, as the namespaces its default label names ([writer
rules](#writer-rules)), so it needs a label. An org admin sets it with the same dry run
and hash as the label.

## Declassify role

`declassify_role` names who may declassify the namespace's labelled rows: `admin`, its
admins (the default), or, on a collection only, `group:<name>`, a group granted on it.
With `declassify_review` on, the labelled rows written there are listed for review by
them. A namespace admin sets these two and `label_person_writes` ([person
entries](#person-entries)) without a dry run. The governance journal reads a group as
widening and `admin` as restrictive.

## Reading labelled rows

A read of a labelled or dependent table takes its whole namespace condition from
`label_scope`: `where` (ClickHouse), `where_pg` (Postgres), or `admits` for a row a keyed
read already fetched. An org-wide read asks `context.resolve_org_scope(labelled=True)`,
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
an org-wide read), so a read in an org with no removal entry tests no label column.

`namespace_labels.request_scope`, the loader boot installs, computes this once per request
and set of namespaces from one cached read per org of `label_removals` (the grant cache
kind `label_removals`). A read that fails, or that meets `label_removals_max` entries,
fails closed: the condition becomes `empty(reach_removed)`, hiding every row that carries
any entry. A request with no caller (a worker, auth off) has no reader to hide a row from
and reads the plain filter; so does a process with no loader, such as the CLI. A serving
replica reports not ready until the loader is installed.

The condition applies after version resolution: in the `WHERE` of a `FINAL` read, at the
outer level of an `argMax` read, or on the rows a keyed read returns. `chunks` is
append-only and filtered on its liveness predicate, so its condition goes in the `WHERE`.
A read that ranks from a copy without label columns (`chunk_terms` postings,
`chunk_vectors` candidates) applies the condition to the rows it re-reads on `chunks`.
An org-wide read never serves a shadow row; a member reads a labelled row by naming its
namespace. Write paths that rewrite rows they already hold read every row, so each rewrite
carries the row's label columns.

A keyed or by-id memory read takes the condition the same way. `get_by_key` and
`get_by_id` name the namespaces alone (`key_sql`) in the `PREWHERE` and the whole
condition in the `WHERE` after `FINAL`; a fetch by exact `(memory_id, version)` after a
locate names the namespaces alone, since the located versions already passed the
condition. A read that resolves versions with `argMax` selects the newest version's label
columns under their own names (`label_scope.NEWEST_LABEL`) and tests the condition in its
`HAVING`.
A history reads each version under the condition, so a hidden version is absent from it;
a decision record's history does too, and the decision extractors, which continue a
record, read every version (`held_decision_record_history`).
A Postgres head read puts `where_pg` beside its other terms; a read that loads heads by
id or by key and filters them in Python (`heads_by_ids`, `live_heads`, the conflict
check's peer heads) applies `admits` to each head. The conflict check, the dedupe reads
and the pinned-peer statement take the condition too, so a write is judged only against
the rows its caller may read, and a hidden row reads as absent to the request. A write
that holds the ids it rewrites reads them with `written_heads_by_ids`, which leaves no
row out.

A memory search computes the scope of each namespace it reads once
(`retrieval.label.labelled`, held as `SearchQuery.label`), and every leg renders that one
scope: `search_sql.names_sql` where the leg resolves versions, `search_sql.names_key_sql`
in a `PREWHERE` and in a statement that serves no row of its own, such as a key set or a
parent's date. A query whose scope was never loaded is refused while a loader is
installed. The chunk leg's first stage reads `memory_chunks` without `FINAL` and
carries the condition; its second stage re-reads each candidate under `FINAL` with it, so
a chunk whose newest version is hidden is not served. A chunk whose parent memory the
condition hides is left out with the parent.

`label_scope.terms` gives a read both forms of one scope: the whole condition for the
rows it serves and the names alone for the tables beside them that hold no label column
(ledgers, projections, parses, the graph tables), and for a read before version
resolution. A statement kept as a constant marks the places instead: `/*names*/` for the
whole condition and `/*key*/` for the names alone (`/*names:m*/` over the alias `m`).
`label_scope.fill` renders a scope the read already holds into those places, and
`label_scope.filled` computes the request's scope first.

A statement that only names keys or ids, which the read then fetches again under the whole
condition, reads the names alone, and so does a guard that withholds: the `high` and
redaction checks and an edge's support check read every version of the rows a read names,
a hidden one too, since a guard that skipped a hidden version would serve what it
withholds. `reads.rows_at_keys` takes its scope as an argument: a read that serves passes
the request's, and a write passes the plain filter of the namespace it rewrites
(`label_scope.plain`).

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
  count and carries the label columns.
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
- A working-memory get reads the block's newest row under each name, which the writes
  share, and serves the one the scope admits ([working memory](#working-memory)); a render
  and the scratchpad reads take the condition after `FINAL`. The Postgres blocks hold the
  label columns as columns, and their reads apply `admits` after the fetch: a hidden block
  reads as missing and takes a place of the read's limit.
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
  key's list above its first hidden version, which then reads as cut. Under the Postgres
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
that takes `label_scope.plain` without its reason in `PLAIN_SCOPE` or builds a `LabelScope`
by hand.

### Lapsed removals

A grant or setting change hides rows in place: no row is rewritten, moved or embedded
again. The lapse rule reads the org's primitives (`namespace_labels.primitives`): each
namespace's incarnation and default label, the working namespaces, the collection tree,
the collections granted to everyone and to the public, and the org-readable code
namespaces. Each comes from its own cache and moves with its own watermark, so every
replica applies a change within `acl_watermark_poll_seconds`, or `grant_cache_ttl_seconds`
where no watermark is written. A collection is granted to everyone when it or an ancestor
holds the grant (`label_scope.grant_facts`), walked up the tree as the gate walks it
(`collection_tree.lineage`), while a public grant reaches only the collection it names.
An entry lapses when:

| Change                                                                                    | Entries that lapse                                                               |
| ----------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| `everyone` revoked on a collection, or on one above it                                    | `everyone` entries of it and of each one below it that holds no grant of its own |
| a collection moved out from under a parent granted to everyone                            | its `everyone` entries                                                           |
| `public` revoked on a collection                                                          | its `public` entries                                                             |
| a code namespace no longer org-readable                                                   | its `org_readable` entries                                                       |
| `public` granted on the target, or on every namespace of a working target's default label | the target's `everyone` and `org_readable` entries                               |
| the target's default label narrowed                                                       | its `default_label` entries for the names it left out                            |
| the target made a working namespace whose whole default label the public reaches          | the target's `everyone` and `org_readable` entries                               |
| the removed namespace erased                                                              | every entry of the earlier incarnation                                           |

The same rule over the primitives before and after a change (`label_scope.with_change`,
`newly_lapsed`) names the entries the change would lapse. A dry run reads it
(`namespace_labels.lapse_preview`): `grants.revoke` with `dry_run` for `everyone` or
`public`, and the default label's dry run. A preview reads the summary entries that name
the namespaces the change reaches, or those of the targets it changes, at most
`ENTRIES_READ_MAX` (100,000) or one more than `label_removals_max`, the larger. A read
that meets the bound logs the org and refuses 503 rather than undercount; only an org
past `label_removals_max`, whose rows with an entry every read already hides, meets it.
The preview lists each target with the rows its newly lapsed entries hold by estimate.
The estimate is the summary's, over the target and its derived shadow, so it can count
shadow rows the caller cannot read; an entry no count has estimated yet adds nothing, and
its target is listed as not counted (`counted: false`), its rows a lower bound. A target
is listed only when it holds rows, or entries not yet counted, and the caller reads it
(`authz.row_reach` answers yes): a target the caller does not read, or whose reach cannot
be verified, leaves no name, count or absence in the reply. The list is cut at
`LAPSE_PREVIEW_TARGETS_MAX` (200) after that filter. The default label's dry run applies
both settings it changes, the default label and `working_for`, before it counts.

A copy carries no label column as stored: it computes its own from what the source row
passes on (`labels.label_for_copy`), so a removal the source carries, lapsed or not, stays
in the copy's label or in its removals. A copy rule's copy is labelled as a workload's
write citing the source: the source namespace's entries, its default label's, every entry
of its label and the holder of every removal it carries. `memory.copy_to` and
`memory.cross_promote` label their copy the same way as the caller's write into the
destination, under its writer rules and the destination's facts as its `memory.set` reads
them. A person's own reach stands in for what it reads where the destination does not
label people's writes, so a person's copy there leaves the source namespace itself out;
every other copy, a bot's among them, names it. A copy whose label holds a person's entry
is that person's row, filed under the person as any such write is. A labelled copy is
stored in the destination's shadow after its label set and removal entries are written,
and supersedes the key's live version under the other name; a copy whose label cannot be
stored is refused with the label rule's reason (`label_too_wide`, `derived_from_mirror`),
the copy rule's refused item for a run. A copy does not carry items, so a source row whose
label carries them is never copied: 422 `derived_from_mirror`, with no namespace named.

### The removal summary

`label_removals` holds, per entry, `est_rows`, a planning estimate of the head rows that
carry it, and `cleared`, set once a verifying count found no row carrying it. A head's
chunks, embeddings and fields go with it, so the estimate counts them only for an entry no
head carries. Neither decides a read: the predicate applies every lapsed entry, cleared or
not. A dry run reports the estimates.

The `label_upkeep` worker keeps the estimates. Each pass reads, per org, the entries due a
count, the oldest count first and at most `RECOUNT_ENTRIES_PER_PASS` (500): those no count
has estimated yet and those last counted a day ago or more, cleared ones included. For
each target one statement counts the rows of the target and its shadow that carry each
entry, over every table that carries `reach_removed`, head rows apart from dependent ones,
with `FINAL` on a `ReplacingMergeTree` table and `max_execution_time` 120
(`COUNT_SECONDS`) for the whole count; memory heads and working-memory blocks are counted
in Postgres under its memory authority. A target is started only with room left in the
pass for its count and its daily read. Each counted entry is written back whole by a
waited insert: cleared with no row, live with its count otherwise. A cleared entry rows
carry again is re-opened, and once a day per target the entries its rows carry and the
summary lacks are added with their counts; each is counted in
`loom.labels.summary_repaired`. An added entry moves the org's removal watermark, as a
write's new entry does, since no process holds it yet. A count that fails or times out, or
a read of what a target's rows carry that meets `CARRIED_MAX` (10,000) entries, leaves the
target's entries as they were, and an org whose due entries cannot be read is left for the
next pass; the pass goes on with the next target or org. Before it writes, the recount
asks the erasure ledger for an erasure unfinished since it read the entries that may reach
the target, and leaves such a target as it was: the erasure deletes its entries, and the
write would bring them back. A target left as it was rests for an hour in the worker's
process: the due read leaves its entries out, so they take no other entry's place and no
pass time. A pass starts at the org the last one did not finish (the pass's resume
cursor), so an org whose counts outlast a pass keeps no later org from its count. The
recount moves `counted_at` at every count, so an erasure replay does not date the
summary's writes by it: each entry is written with the rows that carry it, which date the
write. `label_upkeep.rebuild_target` recounts every entry of one target and every one its
rows carry; a read at its bound, the summary's or the rows', refuses rather than recount a
part.

## Computing a write's label

`memory.set`, `memory.pin` and `knowledge.upsert` compute each write's label once, in the
op's wire handler, before any lock or retry (`server/memory/app/labels.py`, with the pure
rules in `server/memory/domain/labels.py`); `memory.bulk_set`, `memory.import` and
`knowledge.bulk_add` compute one per entry ([each entry of a bulk
write](#each-entry-of-a-bulk-write)), and an ingest op one per item it stores ([ingest
writes](#ingest-writes)). Internal callers of the same write paths compute none. Which
ops, workers and statements store content, and how each labels it, is held by the
[derivation census](#derivation-census).

### Writer rules

A write follows the bot rules or the person rules, by the kind of credential its token is
(`labels.writer_of`). Every token the server mints names its kind in the `ck` claim
(`principals.CREDENTIAL_KINDS`); `tests/unit/test_credential_kind_claims.py` fails for a
mint, delegation or hand-built delegation in `server/` that names none. A token without the
claim, or with a kind this build does not know, is read from its other claims.

| Kind              | Rules  | Token                                                                          |
| ----------------- | ------ | ------------------------------------------------------------------------------ |
| `registered_bot`  | bot    | a registered bot's own token, and a delegation token a bot holds for a person  |
| `agent`           | bot    | an agent's token from agent sign-up                                            |
| `service_account` | bot    | a service account's token from the dashboard or the admin API                  |
| `minted`          | bot    | a token `loom mint-token` mints without `--user-token`                         |
| `workload`        | bot    | an agent's token exchanged under a workload trust                              |
| `person`          | person | a person's sign-in, and a token minted with `--user-token`                     |
| `personal_agent`  | person | a personal token that reads as its creator                                     |
| `public_client`   | person | a public client's delegation token: it acts for the person who signed in to it |

A trusted caller acting for a person (`X-Loom-On-Behalf-Of`) follows the bot rules,
whatever its token names; an assistant answer's token names its asker's kind.

The label is gathered from:

- for a bot, the reads of the request's run and the runs it continues, when the run is in
  the bot's family; when that record holds no read, the reads of the bot's token run for
  the write's delegator and audience. When the run did record reads, the namespaces only
  the token run read are left out of the label and named in the audit row
  (`token_run_excluded`, counted as `loom.write.token_run_excluded`);
- for a person, the same run reads only in a target whose label settings turn on
  `label_person_writes`, which a namespace admin sets with `namespace.register`
  (`loom namespace set <ns> label_person_writes=true --apply`); elsewhere the person's own
  reach stands in for them, and nothing of the run is looked up. In such a target a run
  that lost reads refuses the write 503 `derivation_pending` until the person writes from
  a new run, and a personal agent's write that names no run of its own and sends no
  `derived_from_run`, `derived_from` or `labels` is refused 422 `derivation_required`
  with `setting: label_person_writes`, on every op;
- the run the write cites in `derived_from_run`, once the writer may cite it: a run of its
  own family, or of a bot that names the writer its companion writer, begun within
  `LOOM_RUN_READS_RETENTION_DAYS`. Any other run is refused 422 `derivation_unknown`, with
  one body for every case;
- each `derived_from` item the writer reads (`memory:<namespace>/<key>` on the memory
  writes, a source document on `knowledge.upsert`): its namespace, the namespaces that
  namespace's default label names, and the entries and removals of the item's own label.
  An item the writer may not read adds what a missing one does: nothing. A shadow name in
  `labels` or `derived_from` is refused 422 `label_shadow` before any of it is read;
- the namespaces `labels` names, with those their default labels name. `labels: []`
  declares content from outside Loom.

A bot registered with `--declares-derivation` may send `derived_from_complete: true` with
`derived_from` or `labels`: its label is then built from those alone, and the namespaces
its runs read beyond them are named in the audit row (`excluded_reads`, counted as
`loom.write.derivation_declared_complete`). The flag is read from the bot's token, or from
the bot's row for a delegation or acting-for token. From any other writer it is refused 422
`declares_derivation_required` before any record is read.

### Person entries

A bot's read for one person (the audience `user:<P>`) answers that person alone, so a
write it derives from carries the person's entry in the bot's form, `user:<p>/<bot>` (the
person lower-cased, the bot's run family after the slash): from the write's own audience,
from the audiences of its run's reads, and from the person entries of the rows it read.
A companion writer that cites such a run carries the plain `user:<p>`, as does a write from
a row that carries another bot's form. A person's write carries none: what a person reads
is theirs to share. A write whose label names more than one person is refused 422
`label_too_wide` with `cause: persons`; a person entry is never removed, and counts as one
namespace towards the width.

A write that carries a person entry is that person's row: the write stores the person as
its `user_id`, and one that names another concrete user is refused 422
`person_entry_user`; an address is read as the login handle the directory ties it to.
Person entries a write declares in `labels` are lower-cased like the rest.

A working namespace (its `working_for` names the bot, and it has a default label) is read,
for that bot, as the namespaces its default label names in place of itself: in the run's
record of a reply, and in a `derived_from` item read from it.

The removals then drop what every reader of the target reaches anyway, each kept as a
removal entry (`<entry>:<rule>`): the target itself, a person's own personal collection,
the target's default label (`default_label`), what the public reaches (`public`), and,
when the public does not reach the target, what everyone in the org reaches (`everyone`,
or `org_readable` for org-readable code).

The first refusal that applies answers, 422 `VALIDATION_FAILED` with its `reason` and the
`namespaces` it names:

| Reason                | When                                                                                                                                                                                                                                                        |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `derived_from_mirror` | The label of an op that stores no content (a copy, a source's upload) would name an access mirror, whose items each have their own readers; an op that stores content takes the items instead ([outcomes](#outcomes))                                       |
| `label_too_wide`      | More than `LOOM_WRITE_LABEL_MAX_NAMESPACES` (16) namespaces remain after the removals (`cause: width`), a run's record holds more reads than one label reads (`reads`), or the label names more than one person (`persons`, `limit` 1)                      |
| `derivation_required` | A bot's write declares nothing and its runs recorded no read, or declares `labels: []` after reading other namespaces, which the body names; a personal agent's undeclared write into a target that labels people's writes (`setting: label_person_writes`) |

A stable op (`memory.set`) stores a bot's write that declares nothing and read nothing
without a label instead (never a refusal that names a `setting`): it answers
`label_checked: false` with `label_unchecked_reason: "derivation_required"` and counts the
write (`loom.write.derivation_missing`). A record or label state that cannot be read
refuses the write 503 `BACKEND_UNAVAILABLE` with reason `derivation_pending`, retryable
after 5 seconds.

A write whose label is empty is stored in its target, with the label's removals in
`reach_removed`. The audit row of a stored write (`memory.set`'s receipt, and one
`knowledge.upsert` row per stored upsert) carries the writer rule and kind,
`label_checked`, the declaration (`external` for content from outside Loom, `complete` for
one built from its declarations alone) and the cited run, with `token_run_excluded`,
`excluded_reads`, a public client's bot (`act`) and the `derived_from` references the
write sent when there are any, never content. `loom doctor --rollback-to` reads the
writer rule of these rows, those of the bulk ops and of source uploads included, to find
the bots that wrote.

### Each entry of a bulk write

`memory.bulk_set`, `memory.import` and `knowledge.bulk_add` take `derived_from`,
`derived_from_run`, `labels` and `derived_from_complete` on each entry, and compute every
entry's label before anything is written (`bulk_labels.write_labelled`,
`writes.handle_knowledge_bulk_add_op`). The run evidence is read once per call: inside
`labels.one_call`, the request run's record, the token run's, a cited run's and whether
the target labels people's writes are each read once, and each entry adds its own items
and declarations. Each entry's label also keeps the label of the version it replaces when
the writer is served that version: a memory key's versions under the target and its
shadow are read for every key at once (`labels.key_pairs`), a document's for every
address at once (`source_claims.served_documents`), each with its version and label
columns alone. `LOOM_WRITE_LABEL_MAX_NAMESPACES` bounds each entry's label. There is no
call-level declaration: each entry sends its own.

- **Refused alone.** An entry whose label a write of it alone would refuse is answered
  with that refusal's reason and is not written; the other entries are. `memory.bulk_set`
  answers it as the entry's `conflict_verdict` with `version: 0` and the refusal's text
  in `next`, `memory.import` as a `refused` result with the reason and that text in
  `message`, and `knowledge.bulk_add` as a `refused` outcome with the code, reason and
  message. Over MCP the entry's `next` is the refusal's MCP text. A
  record or label state that cannot be read refuses the whole call 503
  `derivation_pending` before any entry is written.
- **Written apart.** An entry whose label names no namespace and drops none, over a key
  with no version in the shadow and none hidden from the writer, is written with the rest
  by the batch path, which reads a key's versions with no label scope. Any other entry,
  and every entry of its key, is written alone, as a single write stores a labelled one:
  its label stored first, then the row in the target's shadow (or the target, for a label
  that only drops namespaces), over the one current version of its key, with the same
  checks. The batch path has no shadow, so this keeps one way of storing a labelled row.
  The entries of one key are written one after another in request order, and four keys
  at once (`labels.ALONE_AT_ONCE`), so, as in the batch, an entry is not compared with
  another key's entry of the same call. Each such entry costs a single write, so a call
  writes the first 200 of them, and answers each one past them, and every later entry of
  its key, `labelled_entries_over_limit` on its own result, which another call writes.
  The bound is the most sets the Python SDK coalesces into one `memory.bulk_set`, so no
  coalesced burst meets it, and `memory.import` takes no more entries than that. A memory
  entry written alone stores no extraction-only field (`topics`, `concepts`, `derived`,
  `question_topic`, `temporal_anchor`, `temporal_confidence`), and runs neither of the
  call's `contextualize` and value-update detection (`detect_updates`, or
  `LOOM_MEMORY_EXTRACT_VALUE_UPDATES` when the call leaves it unset): its result's `next`
  names each field it sent and each option the batch would have run. It is answered as
  the batch answers an entry: a merge with `version: 0` and no `memory_id`, a dry run
  with a version above 0, a dry run over a pinned key or a pinned peer as the refusal of
  the write (below), and a merge on a call that reinforces nothing (`memory.import`)
  reinforces no row.
- **Its write refused.** A 4xx of an entry's write alone is answered on the entry: a code
  the batch answers per entry as the batch answers it, listed where the batch lists it
  (`skipped_pinned`, `rejected_pinned`, `skipped_locked`, `skipped_blacklisted`,
  `skipped_checks_required`, `skipped_review_required`), any other on `memory.bulk_set`
  as `write_refused` with the code in `next`, on `memory.import` as a `refused` result
  with reason `write_refused` and the code in `message`, and on `knowledge.bulk_add` as a
  `refused` outcome with its code and message. An entry body the single write rejects
  answers the same way, naming the field. A stored entry is listed as the batch lists its
  verdict (`proposed`, `merged`, `duplicates`, `conflicted`, `retyped`), the lists in
  request order. A 5xx fails the call once the batch and every other key's writes alone
  have ended, the later entries of its key unwritten; a retry with the same entries
  restates them.
- **Answered.** Each result carries `label_checked` and `input_namespaces`, and each op
  answers `labels_applied`, how many entries sent `labels` and had their label computed
  from them (an entry then refused for its write or past the bound included; on
  `memory.import`, the first entry of each text alone, and on its dry run too), which
  `APPLIED_FIELDS` names as the proof of each entry's `labels`, `derived_from_run` and
  `derived_from_complete`, and of a memory entry's `derived_from`: a server a release
  behind drops them unnamed and answers none. `knowledge.bulk_add`'s `sources_linked`,
  `replaces_linked` and `unchanged` count the entries written alone too.
- **Audited.** An entry written alone leaves the audit row its single write leaves, under
  the call's op (`memory.bulk_set`, `memory.import`, `knowledge.bulk_add`).
  `memory.bulk_set`'s one row for the batch (`memory.import`'s batch is written through
  it) names the call's writer rule and kind and, by key, the other label fields of each
  stored entry whose label it declared, was stored unchecked or cites a run or items
  (`labels.bulk_audit_fields`). `knowledge.bulk_add`'s batch leaves no audit row.
- **Coalesced sets.** The Python SDK sends a burst of `memory.set` calls as one
  `memory.bulk_set`. A coalesced set whose entry wrote nothing under a verdict the SDK
  neither raises nor answers from the row (a refusal for its label, `write_refused`,
  `labelled_entries_over_limit`) goes out again as a `memory.set` of its own, in order,
  and its caller gets that answer. A Python SDK a release behind reads such a row as a
  write that changed nothing, with no error, so a bot whose sets may be refused for their
  label or by their write alone needs this release's SDK, or `coalesce_sets=False`, to
  see those refusals.
- **Unchecked.** On the stable ops, `memory.bulk_set` and `knowledge.bulk_add`, a bot's
  entry that declares nothing after its runs read nothing is stored with
  `label_checked: false`, as a `memory.set` is; `memory.import` refuses it.

An import's re-run compares each key with the version the writer is served under the
target and its shadow, so an entry an earlier run stored apart is left as it is, and no
entry is skipped against a version the writer may not read.

### Ingest writes

An op marked `ingest` stores content an upstream carries in:
`knowledge.source.worker.put` stores a source's copies. An item that sends `labels` or
`derived_from_run` is labelled from them, as any write is; one that sends neither
declares an implicit `labels: []` (`Declared.implicit_empty`). The implicit declaration
stands only when neither the request run nor the token run recorded a read; otherwise
those reads label the item. When it stands, the label's declaration is `implicit`, which
`loom.write.label_declared_empty{declaration="implicit"}` counts once the copy is stored.
An upload is labelled only where its copy is about to be written, so one answered
`unchanged` or `over_cap` reads no run record, and one whose write is then refused
(`over_budget`, a required suite) counts no declaration. Whether a mirror's upload stores
a copy depends on the copy the mirror holds, so its count is private work, which the
mirror's scope keeps from every public metric to the end of the request. The token run's
record is read for each copy written, never kept across uploads: a read recorded between
two uploads labels the later one.

A source whose stored options say `derived: true` carries content built from Loom reads:
its items take no implicit declaration, and one that sends neither `labels` nor
`derived_from_run` is refused 422 `VALIDATION_FAILED`, reason `derivation_required`,
`cause: derived_source` (`labels.source_entry_declaration`); the turn goes on. No
registration op sets the option yet. A copy is labelled from its upload alone, never
unioned with the copy it replaces, since it holds the upstream's text. A copy is stored,
listed, counted and retired in the source's home alone, so a copy whose label names a
namespace is refused: 422 `label_too_wide` with `cause: source_copy` and `limit: 0` on a
namespace source, and on a mirror, whose copies are read through their own access lists,
422 `derived_from_mirror` for a label that names or drops a namespace. Each stored copy
leaves one audit row with the label's fields, the implicit declaration's included, and
the sha256 of the copy's address, never the address.

## Derivation census

`tests/unit/test_label_derivation_census.py` holds every path content takes into a
labelled or dependent table (`label_scope.LABELLED_TABLES`, `DEPENDENT_TABLES`) to an
account of its label:

- **Statements.** Each function under `server/` that inserts into such a table is listed
  with what labels its rows: one op, one worker, a rewrite or copy that carries the label
  columns of the rows it replaces, or a table's one insert that stores the label columns
  its callers computed. A statement is a `.insert(<table>, ...)` call or an
  `INSERT INTO <table>` literal, its table read from a string, a module's constant or one
  imported from another server module (`tests/unit/_insert_sites.py`, which the chunk
  insert census shares). A client insert whose table is passed in a variable is listed in
  `_insert_sites.UNRESOLVED` with the tables it may write, and an unlisted one fails.
- **Ops.** An op that writes and may take content is marked `stores_content` (it computes
  a label per write or per entry, takes `labels` and answers `label_checked`) or `ingest`
  (it takes `labels`), or is listed with why: it stores no row of such a table, it
  rewrites or tombstones rows it read with their label columns, or it stores content
  without a computed label yet. An op may take content when its input has a field a tag
  or name rule calls content (`content_fields`), a string field no rule classifies
  (`unclassified`: input models need not classify their fields, so a text field under any
  other name counts), or when a hook sends it session text (`session_content`). An op
  that takes no content and stores rows built from rows it read (a copy, a merge, a
  promotion) is listed in `DERIVES` with whether its rows carry their sources' labels or
  are stored unlabelled; no check finds such an op, so the list is kept by review. An op
  sets at most one mark, and every marked op has an integration case
  (`tests/integration/label_store_cases.py`). An ingest op that names a source declares
  each item through `labels.source_entry_declaration`.
- **Workers.** Each row of the worker registry has one row in
  `server/workers/derivation_census.py`: it writes no content row (`no_content`), carries
  the label columns of what it rewrites (`carries`), reads no shadow so writes no
  content a label names (`skips_shadow`), labels what it derives with the union of its
  inputs' (`union`), stores what an upstream carries in under the implicit declaration
  (`ingest`), or stores content with no label computed yet, as the op it replays does
  (`unlabelled`). A `skips_shadow` worker also leaves out a row of the namespace that
  carries removals (`reach_removed`), since what it writes carries none
  ([Derived rows](#derived-rows)).

A new op, worker or insert fails the census until it is classified.

## Derived rows

A worker or a sync step that builds rows from other rows never reads a labelled row, and
a derived row carries the removals of the rows it was built from:

- A pass leaves a derived shadow out of the namespaces it picks
  (`labels.skips_namespace`), and its input rows go through `labels.derive_from` before
  any model call or text read. That drops every shadow row and every row with a label set
  and counts them in `loom.labels.derivation_skipped{worker}`. Until every live build
  runs `label_scope.DERIVED_LABEL_MIGRATION` it drops a row that carries removals too: an
  older build's rewrite of the derived row would drop them.
- A row in a `carries_removals` table is written with `label_set_id = 0` and the sorted
  union of its sources' removals (`labels.carried`). These tables are `entity_summaries`,
  `entity_communities`, `conversation_threads` (and its Postgres twin), `item_links`,
  `item_link_ends`, `document_facets` and `item_derivations`. The conversation titler
  titles a thread from its plain turns and stores their removals on the thread. A link, a
  facet and a derivation record copy the owner document's label columns, and
  `item_link_ends` takes them through its view.
- A `resolves_source` table (`session_summaries`, `derived_facts`, the entity graph
  tables, `decision_sources`, the code and document link tables, `address_aliases`,
  `link_audit_labels`) holds no label column: a read resolves the label of the source
  rows it names. A session summary is served only while each source head is admitted
  under the reader's scope. A worker that derives from summaries (the reflection
  distiller, the period digest) takes only a summary whose every source is a plain row
  with no removals.
- A worker that writes `loom.memory` rows through a memory op (the profile fold, the
  structured profile) leaves out a row that carries removals, since the op stores none of
  them.

Reads of a `carries_removals` table take the label condition, as reads of a labelled table
do. A thread title or an entity summary whose removals hide it from the reader is not
served. An entity community carries no removals of its own, since the graph it partitions
names entities of many rows, so a namespace's communities are withheld whole from a reader
for whom any removal of the namespace lapsed or whose removals could not be read.

### Adding a derived table

A table of rows a worker or a sync step builds from several rows registers in
`label_scope.DERIVED_TABLES` with its rule. A `carries_removals` table is created with
`label_set_id UInt64 DEFAULT 0` and `reach_removed Array(String) DEFAULT []`, its writers
set them as above, and every read of it takes the label condition
(`tests/unit/test_label_scope_reads.py`). A `resolves_source` table holds no label column,
and its reads resolve their source rows' labels. `tests/unit/test_derived_tables.py`
holds each registered table to its rule.

## Snapshots, restores and transfers

A namespace snapshot reads the namespace and its derived shadow under the caller's label
condition, so it holds the labelled rows its caller may read. Each memory row carries
its `input_namespaces` and `reach_removed`; the set id is computed again on restore, and
the cited run is left out.

`namespace.restore` stores a row with entries in the target's shadow under the set id of
its entries, and a plain row in the target. Before any row, it stores each label set under
the shadow and each removal entry in the target's summary (`labels.record_write`): a
removal entry the summary lacks would hide the row from no reader. A labelled row waits
for every live build to store labelled rows, and a removal for every build to apply them
(503 `rollout_incomplete`). A restore writes no incarnation. A payload from a build
before this one has no label fields, and its rows restore plain.

`loom instance export` exports the memories of each namespace and of its shadow, and
leaves behind a document that carries removals (`documents_with_removals` in the
manifest): a document lands through `knowledge.upsert`, which stores none. On import an
entry or a removal that names a namespace the plan lands names that landing at the
destination's incarnation of it (`labels.remap_entries`), and the label sets and removal
entries are stored before the rows. An entry naming a namespace the plan does not land
keeps its name. The plan refuses it while the destination org holds a namespace of that
name; otherwise the import gives the name a fresh incarnation first, so no namespace
made under it later reads those rows. A merge stores a memory through `memory.bulk_set`,
which labels only the import's own writes, so the plan refuses a merge of a row that
carries a label or removals: land the namespace as a created one.

Neither carries a row whose label carries [per-item entries](#per-item-entries): a payload
and a bundle carry a label as its entries alone, and the restore or import would serve the
row by them. A snapshot reads its rows under `per_item_ceiling("none")`, and
`loom instance export` leaves behind every shadow row whose label set it did not read,
before the rows, as one that carries no items (`memories_with_items` in the manifest).

## Storing a labelled write

A write whose label names a namespace is stored in its target's shadow
(`labels.store_namespace`), with the label in its row: `input_namespaces` (the entries),
`label_set_id`, `reach_removed` and `derived_from_run` (`labels.label_columns`). The row's
search document and chunks carry `label_set_id` and `reach_removed`. Before the row,
`labels.record_write` stores what a reader needs to decide on it: the label set under the
shadow in `label_sets`, and each removal entry the target's summary lacks, or holds
cleared, in `label_removals`. Both are waited inserts (quorum, never buffered), or
Postgres rows under its memory authority; an entry already held is not written again and
its estimate is never lowered. A new removal entry moves the org's `label_removals`
watermark, so every process reads the summary again. When either insert fails the write is
refused 503 `derivation_pending` and nothing of it is stored; an entry whose row was not
stored only adds a predicate.

Everything else the write decides runs on the target: its key lock, blacklist, conflict
check, dedupe, policies and checks; a `knowledge.upsert` is judged by the target's review
rules and required suites. What would derive from the row in the target's own tables is
not written: a row in a shadow flags, retires and refines no row of the target, projects no
entity edge or stated relation, and runs no restate probe. A memory write versions its
row over the head under the name it lands in ([one current version per
key](#one-current-version-per-key)). A document stored in a shadow keeps its claim, head and
effects there; a `derived_from` entry that names no namespace still names the target; a
write that sends `replaces` is refused 422, and a write the review would hold as a draft is
refused 403 `review_required`, since no reviewer of the target reads a draft stored apart.
No index state is kept for a shadow (`state.write_build` and `write_method` refuse one), so
no index copy holds its rows: a shadow is searched by scan. A shadow counts as restricted
(`authz.may_be_restricted`).

The reply names the target: `namespace` is the target, and `input_namespaces` lists the
namespaces the stored label names (empty for a write stored in its target).

### Reading a shadow

`namespace_labels.request_scope` adds each target's shadow to a read that names its
targets (`_with_shadows`): the shadow's label sets (`shadow_sets`, cached per shadow as
grants are, and dropped by the write that adds a set) whose every entry the request holds
now, at the namespace's current incarnation (`label_scope.set_admitted`). The request holds
a namespace when the gate admits its caller to it (`authz.claims_reach`; an answer it could
not verify holds nothing) and, under a narrowed audience, the audience reads it too
(`reach.audience_allows`). The condition then reads `OR (namespace = '<shadow>' AND
label_set_id IN [...])` inside the target's group, and `key_sql` names the shadow beside
the target. Past `SHADOW_IDS_BOUND_MAX` (1,000) readable sets, the term reads the shadow's
sets in a subquery of `label_sets` that applies the same rule, so no statement binds an
unbounded array; Postgres binds the whole array. Under an audience, `withhold` holds the
sets the caller reads and the audience does not, which `withheld_sql` renders for a count.
A read of the sets that fails serves no shadow row and keeps the removal part of the
scope.

A person entry is held by whom the request reads as, never through a grant
(`label_scope.entry_admitted`). `user:<p>` and every bot's form of it are held by P read
as with no audience or the audience `user:<p>`: P's own token or personal token, a
delegation for P, or a strict caller acting for P (an attribution caller reads as nobody).
A bot form `user:<p>/<bot>` is also held by that bot's request under the audience exactly
`user:<p>`, never under no audience, where the bot's answer could reach a group. That
request must read as nobody (the bot's own token) or as P: a delegation reads no further
than its person, so a bot acting for P1 under the audience `user:<p2>` holds none of P2's
entries. The reader is compared by login handle (`aliases.canonical_subject`),
lower-cased; the bot by its run family, which the memory plane's writer rules give the
loader at boot (`namespace_labels.install`). The subquery past the bound applies the same
rule.

An org-wide read never serves a shadow row, an org admin's included: a labelled row is
read through a read that names its target. A keyed memory read over a key the target and
its shadow both hold answers the newest version.

A reply names the target wherever it would name the shadow
(`label_scope.present_answer`, applied by the transport once the read is recorded): a
`namespace`, a reference such as `memory:<target>/<key>`, a name in text, a key of a count
by namespace. The stored rows keep the shadow, so the read's record and receipts tell a
shadow row from a target row, and a follow-up call that names the target reads the same
row.

### Recording the labelled rows a run read

A served row adds its label to its run's record (`request_work.note_served_row`): a shadow
row each entry of its label set (a person entry at incarnation 0), and every row the
namespace of each removal entry it carries. A read whose statement did not select the
label columns records what any row of its namespace could carry: on a shadow, every set
the request may read there; on a target or shadow, every removal of the target's summary.
Each such fallback is counted (`loom.run.reads_label_fallback{kind}`, `shadow` or
`target`), so a read path that does not select the columns shows there. A set or summary
that cannot be read refuses the record, which fails closed as any record does.

MCP lists `labels` on the memory and working-memory writes and hides `derived_from`,
`derived_from_run` and `derived_from_complete`; the coding listing, at its ceiling, leaves
out `labels` on `memory.set` and `working_memory.set` too, and a call that sends it is still
served. Over MCP the `derivation_required` refusal names only `labels`.

## Per-item entries

A label can carry per-item entries: the mirrored documents its row was derived from, each
named by its mirror and source URI (`label_scope.ItemRef`). Such a row is served only to a
request that every item's current access list admits, as a read of the item's mirror
admits its copy.

The items of a label are stored once per distinct set in `label_item_sets`, one row per
set and item, under the set's id (`label_scope.item_set_id`, the id of its item keys,
whatever their order). The label set names that id and how many items it holds
(`label_sets.item_set_id`, `item_count`), and its own id covers them
(`label_scope.label_identity`: the id of its entries with `items:<set id>` beside them),
so a row's own columns do not change, and a label of items alone has an id and is stored
in a shadow as any other label is. A set is stored by a waited insert before the label
set that names it and before any row that carries it (`labels.record_item_set`, which
answers the id that label names; a write, whose settle names the id first,
`labels.record_items`); writing a set again stores nothing new. An item that lacks a
mirror or a source URI, or whose mirror or source URI holds a newline or a unit separator,
which the set's id joins its parts on, is refused before any write, so two different sets
never hash the same text. An item is never an entry of `input_namespaces`.

A privacy removal's whole purge of a document retires every item set that holds it before
it deletes the document's items: it adds the set's retired row
(`label_scope.RETIRED_ITEM`, an empty mirror and source URI), so no label set that carried
it reads again, whatever is written at the address later. No set's items are stored
under the id of a retired set: `labels.item_set_for` names the id of the first generation
no purge retired (the item keys with `generation:<n>` beside them). No process remembers a
set as stored, since a purge in any process can retire it, so each write reads whether its
set was retired and then writes the set.

`_with_shadows` loads the item set of each label set whose entries the request holds
(`namespace_labels.item_sets`: read with sequential consistency, one statement per part of
the ids that fits a form field, or from Postgres under its authority), once per request. A
set that loads fewer items than its `item_count` is refused: an erasure took part of it. So
is a set holding the retired row, whatever it loads. The items of the sets left are checked
once per distinct item per request (`namespace_labels.items_admitted`) by the check the
knowledge plane installs (`server/knowledge/app/item_check.py`): each live mirror maps to
the namespace it mirrors (a decision read), the request must reach that namespace
(`authz.row_reach`), and one read plan over the namespaces left checks each item, 500 at a
time, as a fetch of a copy by its address checks it (`source_access.ReadPlan.check`): its
document still serves it, its source's listing is current, and its list admits the reader. A
copy shared with the whole org or by link admits every reader its entry admits, though
search and listing show such a copy only to a reader its list names
(`ReadPlan.discoverable`): a row derived from it is read by every reader who may fetch the
copy, the reader who derived it among them. A read narrowed to an audience gets a plan that
admits no item. A set is readable when every item is admitted: it joins the shadow's
readable sets, and `LabelScope.per_item` names it. An answer that could not be verified, a
check that fails and a process with no check installed admit nothing, and an unverified
answer marks the reply the server's. A request loads at most `LABEL_ITEM_ROWS_LOADED_MAX`
(20,000) item rows, and checks only the items it loaded: in order, a set it has not loaded
counts its `item_count` once its load succeeds and one it loaded counts nothing, and a set
that does not fit is refused and `loom.labels.per_item_check_capped` counts its label sets;
no reply says so. The tasks of one request share that bound and the memo: one
loads and checks at a time, so two scopes built at once load and check each item once. The
check itself reads under a `none` ceiling, so it never loads items again. The check runs
before any statement, so no page, count or cut sees a refused row. No set that carries items
is withheld for a count: its check ran for the request alone.

A read's `per_item` keyword (`label_scope.PerItemMode`) says which of those rows it lets in:
`admitted` (the default) every readable one, `none` none, and `own` only those the reader
wrote (its `actor`, on a table that names the writer; elsewhere `own` reads as `none`).
`label_scope.per_item_ceiling` bounds every read inside a block, and under a `none` ceiling
the loader loads and checks no item, so its scope is kept apart from the request's others.
A write's own-writer clause is no read: under any ceiling it lets in every shadow row of
its writer, so the writer may revise or delete it.
Past `SHADOW_IDS_BOUND_MAX` the subquery reads only the sets that carry no items, and the
checked per-item sets are bound beside it, since no statement can run an item's check. So
the loader takes at most `SHADOW_IDS_BOUND_MAX` sets that carry items from one shadow, the
first by id, and refuses the rest unchecked, counted as the item bound counts them.

A person entry has a kept form, `user:<p>#kept`, held as `user:<p>` is held.

Some surfaces cannot run the check for whoever reads them, and each decides by the row's own
namespace, never by the label state: every labelled row lives in a shadow, and a shadow's
name is reserved. The SQL surface's views serve no row of a reserved name
([SQL surface](../reference/sql-surface.md)). No webhook is registered on a reserved name,
and `webhooks.announce` drops a change in a shadow before it reads the registry, so it
raises no event and reads nothing for one. The pull request block (`decision.pr_block`) and
the instructions plan (`memory.instructions_plan`) read under `per_item_ceiling("none")`:
their text is published to readers no check ran for.

## Per-item reads and attribution

A content read that serves a mirrored document records it as an item read
(`request_work.note_served_item`, which `read_receipts.note_document` calls for a document
of a mirror), and so does a served shadow row whose label set carries items: the record
takes that set's items as the read loaded them. A read that only counts or checks an item
records nothing.

Each item read is a `run_reads` row of kind `item`, `namespace` its mirror and `item` its
source URI, written in the statement that records the reply's namespaces, under each key
that holds it:

- the request's run, when its reads go under it, and the MCP session's run, when its begin
  row names the caller's family or cannot be read (a bot's token run key holds no item).
  A session run with no begin row yet gets one in the same statement, as when it is the
  request's run. The session run is looked up only for a reply that may have served an
  item;
- the reader's writer identity key, `wid:<identity>`, built only by `run_reads.writer_key`:
  `ses:<sid>` for a sign-in session (a dashboard, CLI or OAuth client login), `bot:<bot>`
  for a request that follows the bot rules (a bot's own, delegated and acting-for tokens
  share it), and `tok:<jti>` for any other token.

A row names the person the read was made as (`reader_person`: the caller's own person,
the person a delegated or strict acting-for read reads as, `''` for a bot reading under its
own roles), the person a delegated or acting-for read was made for (`delegator`), and the
audience; `subjects` holds both people, so a user erasure finds the row. A process writes
an item row under a key, for one context, end user and session, again once 300 seconds
have passed under a run, as it writes the run's namespace rows again, and once an eighth
of `labels_token_run_window_s`, as the setting stands at the read, has passed under a
writer identity key, so the newest read that key holds is never older than that. A
process does not learn of an erasure that deletes an item row it stored: a read after the
erasure, in the same context and for the same end user and session, is left out of the
record until that interval has passed in the process that serves it, for up to 300
seconds under a run, as a namespace row is, and for up to an eighth of the window under a
writer identity key. ClickHouse keeps every row, and a read takes an
entry's newest `first_read_at` across its end users and sessions. Under the Postgres memory
authority the item rows go to `run_read_items`, whose primary key holds the item, the
person, the delegator, the end user and the session, in the transaction of the namespace
rows, and a repeated read moves the row's read time and expiry forward. Each end user and
session keeps a row of its own in both stores, so the erasure of one leaves another's
read.

Item reads are recorded once every live process runs `label_scope.PER_ITEM_MIGRATION`,
whose erasure steps and document purge take them. A reply with no run key is read for
its items as one in a run is, from its answer's rows when its handler noted none, but
reads only its shadow rows' item sets, not the namespaces' removals. A record whose insert
fails, whose answer is too large to name its namespaces, or whose label state cannot be
read for a reply that served an item or a shadow row, leaves an `item_incomplete` marker
under each of those keys: a plain insert in ClickHouse, the same upsert in Postgres, so a
later failure moves the marker's time forward. When the marker fails too, the read is
refused 503 `run_label_unavailable`, cause `items`, for a person as for a bot: a later
write could carry what it read.

A write reads its writer's item reads in the statements that read its run records:

- the request run's chain read (`run_reads.reads_of`) reads the MCP session's run in its
  first statement, beside the run. The session run's namespace rows join the run's
  entries, which only adds entries to a label. They do not make the run recorded, so a
  bot's write whose own run and chain recorded nothing is still labelled from its token
  run, which holds the token's reads, the session's among them. The session run's
  `incomplete` marker does not mark the run incomplete, so a new run still writes, while
  its `item_incomplete` marker counts. A run whose chain continues the session's run (a
  `parent` row names it) takes it as a run of the chain, read once, recorded by its reads
  and held by its `incomplete` marker;
- a bot's token run read takes its writer identity key, so a bot's write finds what the
  bot read whether or not it names a run;
- for any other writer, the run's chain read takes the writer identity key. A write of an
  op that stores content reads its run's record for the items it holds even into a target
  that does not label people's writes, where the run's namespaces stay out of the label;
  one made in no run of the writer's reads the MCP session's run and the writer identity
  key in one statement of their own.

A row or marker under a writer identity key counts only when it was written within
`labels_token_run_window_s`, which both statements bind: an older one is not returned,
not counted toward the rows one level reads, and cannot mark the record incomplete. A
run's rows count at any age while they are kept. One level reads at most 20,000 item
entries and, apart from them, 20,000 other rows: item entries past their bound mark the
items truncated (`items_truncated`) and never the namespaces, so a bot whose writer
identity read many documents across its users is not refused `label_too_wide` for them.
`labels.item_evidence` gathers what attributes a write from the records its label
computation loads, its run's, its token run's and its cited run's (`derived_from_run`):
each item entry, whether an `item_incomplete` marker was read, whether item entries were
truncated, and each mirror that a run of the run's or the cited run's record read with no
item entry of that mirror under the same run, a read a build that records no items
served. An item read in another run, or under the writer identity key alone, does not
cover that mirror, since a read records its items under the run that holds its read
rows. A bot's token run is not read for those mirrors: its namespace rows outlive the writer identity window that
bounds its item entries, so they cannot tell a mirror an older build served from one
whose item entries aged out of the window. A bot's write in no run therefore names no
mirror its token run read while no item was recorded, and only its item entries within
the window attribute it.

A bot registered with `isolates_contexts` (`loom bot create --isolates-contexts`, or the
field of `/v1/admin/bots.create`) is attributed per context: an entry under its writer
identity key attributes a write only when it was read for the write's own delegating
person and audience, while an entry under a run attributes whatever its context. Declare
it only for a bot whose host keeps those contexts apart, so that what it read for one
person never reaches a write for another. It narrows which reads label the bot's writes,
so more readers read them: the governance journal records setting it as a widening. A
platform admin signed in as a person registers it (a service account's token is refused
403), or `loom bot create` on the host, and only once every live process runs
`PER_ITEM_MIGRATION`; until then the request is refused 503 `OVERLOADED`, reason
`rollout_incomplete`.

## Outcomes

A write of an op that stores content (`stores_content`: `memory.set`, `memory.pin`,
`memory.bulk_set`, `memory.import`, `knowledge.upsert`, `knowledge.bulk_add` and the
three `working_memory` writes) whose item reads attribute it carries those items in its
label, as an item set beside its entries; a mirror's namespace entry never joins its
label. The write's input names what it asks for at its top level, `per_item_outcome`:
`auto` (the default), `labelled` or `kept`; a multi-row write applies it to every entry,
and each entry is settled on its own. `labels.resolve_outcome` settles the write by the
first row of this table that holds (`labels.decide`, pure):

| Condition                                                             | Outcome                                                                          |
| --------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| More items than `kept_label_max_items` (4,096)                        | refused, 422 `per_item_label_over_limit`, `cause: kept_limit`; nothing is stored |
| `kept` asked, and the write has a person                              | kept                                                                             |
| More items than `write_label_max_items` (64)                          | kept, reason `per_item_label_too_wide`; withheld for a writer with no person     |
| The write has no person                                               | labelled; a `kept` request answers `applied` with reason `no_person`             |
| It revises its person's own kept row and `labelled` was not asked     | kept                                                                             |
| `labelled` asked, or `auto` into a target that labels people's writes | labelled                                                                         |
| Every person who reads the target is admitted by every item's list    | labelled                                                                         |
| Otherwise                                                             | kept                                                                             |

The write's person is the person its request reads as (a sign-in session's, a personal
token's creator, a delegation's), when one of its item entries was read as that person,
or when it holds items its request reads as it writes: those its `derived_from` cites, or
those of the version it revises, which was served to it. A bot's own write and a service
token have none. The readers of the last two rows are read
only when no row above them holds (`labels.needs_readers`): the people granted read on
the target or a collection above it, directly or through a group
(`identity.app.readers.people_reading`). A grant to everyone, the public or an agent, a
group that holds a group, and more than 5,000 people leave them uncounted, so not all
are admitted. `knowledge.app.item_check.check_for_readers` checks them against every
item's list from one read of the evidence that does not depend on the reader and one
batched read of their identities, so the statements do not grow with the people: an item
of a source that is not a shared-credential mirrored one, or whose listing is stale,
admits nobody, and a failed read admits nobody.

- labelled: stored in the target's shadow under its entries and items; a reader is served
  it only when every item's list admits the reader.
- kept: the kept entry `user:<P>#kept` joins its entries, and it is stored as P's row
  (`user_id`) in the target's shadow, served to P alone.
- withheld: the kept entry of its writer identity (`user:bot:<family>#kept`,
  `user:tok:<jti>#kept`, `user:ses:<sid>#kept`) joins its entries; `entry_admitted`
  admits that entry only for a request of the same writer identity (`AdmitContext.writer`),
  under any audience, so it is served to that writer alone.

A settled label holds at most one kept entry, the outcome's own: every kept entry the
label held is dropped first, so a kept entry a revision carries over from the version it
replaces stays only when the revision is kept again. A kept row is its person's, as every
row whose label carries a person's entry is: a write that names another `user_id` is
refused 422 `person_entry_user` ([person entries](#person-entries)).

A `derived_from` item carries per-item entries too: a mirrored copy it cites carries the
copy as an item, and a row it cites carries the items its label set holds, so the write is
settled over what the cited row was drawn from. The mirror of a cited copy never joins the
label, while a mirror its `labels` declare, or one its `derived_from` names with no item of
it, is refused 422 `derived_from_mirror`. An op that stores no content carries no item, so
it refuses a `derived_from` that cites one, 422 `derived_from_mirror`.

A revision keeps the items of the version it replaces (`labels.with_revised_items`): a
keyed write adds the served version's items to its own and is settled again over both,
and a write the server makes keeps that version's label and items as they are. A revision
stays the row it revises, under the `user_id` that row is stored under: a revision kept
for its person over a version stored for its whole target, such as one first settled
labelled, is stored under `-` with the person's kept entry, served to that person alone.
The key holds one current version, and a copy kept under the person's own `user_id` would
leave the version it revises live beside it. Under the Postgres memory authority a
working-memory write whose own per-item reads settled its label, or that keeps the text of
a head whose label set carries items, leaves its transaction once it finds the head,
settles its label over it and stores its item set, and writes in a second transaction; a
write that keeps the text is refused 503 `derivation_pending` when another write moved the
head between the two. Any other write is stored in one transaction.

Each stored row answers how it was stored (`PerItemRow`): a kept or withheld row
`withheld` with its `reason`, `message`, `kept_in` (`namespace`, `user_id`) and
`ways_forward`; a labelled row of a person `withheld_from_readers`, how many readers of
the target the items' lists leave out, counted only when every item's list admits the
caller and omitted when none is; a labelled row whose readers could not be counted, and
every labelled row of a writer with no person, `withheld` without `kept_in`, the same
whether or not a reader is left out. A row no item attributes answers neither. `withheld`
names the items (as `derived_from` names them) only for a caller every item's list
admits, and its message names no item and no count. The answer's `applied` says once,
for the call, when `kept` was asked by a writer with no person. A dry run (`memory.set`
with `dry_run: true`) answers the same outcome, stores no item set, label set or row, and
runs its conflict check under the per-item mode `none`, so its verdict and peers leave out
every row whose label carries items.

A settled write names its item set by the id that set is stored under: the first
generation no whole purge retired (`labels.item_set_for`; a dry run, which reads nothing
more, names the first). The set is stored once the write is settled over the version it
revises, before its label set and row (`labels.record_write`, `labels.record_items`), so a
write refused at that settle stores nothing; a dry run stores none. A copy and a source's
upload, which store no content of their own, refuse a label that names a mirror, 422
`derived_from_mirror`. Each stored write is counted once by outcome and writer kind, as
its item set is stored, and each refusal past `kept_label_max_items` as it is refused,
unless the write is a dry run (`loom.write.derived_from_mirror`).

## Tasks and the run board

A task outcome and a run board line are not memory rows, and the task plane does not read
through the label condition, so a write that stores one keeps its outcome on the row
itself: the ops that store a line (`stores_lines`: `task.complete`, `task.fail`,
`task.wont_do`, `task.progress` and `run.progress`) take `per_item_outcome` and answer
`withheld`, `withheld_from_readers` and `applied` as an op that stores content does.
`labels.line_label` settles the write over the item reads that attribute it, as a memory
write is settled, and the line is stored as two columns: `item_set_id`, the line's item
set (0 for none), and `kept_person`, the one identity that reads its text: the person for
a kept line, the writer identity for a withheld one, '' for a labelled one.

A task's line covers its reason and outcome: `task.complete` and `task.fail` replace both
and store their own line, and `task.wont_do`, which replaces the reason and keeps the
outcome, joins the stored outcome's line. A task event carries the line of the note,
reason and patch it records (`task.progress` sets the event's line and leaves the row's).
A run's line covers `doing` and `last_action`: a report that leaves one of them in place
joins that text's line, and a report that writes neither keeps the row's. A joined line
carries both item sets and stays kept for its holder; one whose two sides are kept for
different holders is refused 409, and a write that drew on no item keeps the stored line.
A question's line is written by `question.ask` and `question.answer` alone (below): a task
write that would store one on a question is refused 422.

- kept or withheld: the line's text is served to its holder alone; every other reader
  sees the row's state, times and owner, and `kept private by its author` in place of
  each text field (`label_scope.KEPT_PRIVATE_TEXT`), and the row is counted.
- labelled: a request whose check refuses an item of the line
  (`namespace_labels.items_admitted`, over the item sets `namespace_labels.item_sets`
  reads) is not served the task or event and does not count it; a run board line's text
  reads as ''. A set whose items cannot be read refuses.

The reads take the rule in the store (`server/tasks/app/per_item.py`): a list or a pull
reads its candidates with `item_set_id` and `kept_person`, checks the distinct sets of
the labelled lines, and reads again with the refused sets left out
(`rows.per_item_candidates`) until a read holds none, so a page is never short; past three
reads or `TASK_COUNT_SETS_MAX` (1,000) sets it leaves out every labelled line. A pull
under the Postgres memory authority reads the labelled todo lines of the inbox first and
claims with the refused sets left out. `task.counts` keeps its statement and subtracts, per
group, the labelled lines the caller's check refuses, read by one statement of at most
`TASK_COUNT_SETS_MAX` + 1 (group, item set) pairs; past the bound it subtracts every
labelled line of each group. `task.updates`, `task.watch` and `task.history` drop the
events whose labelled line the reader's check refuses, and a webhook notice, whose
receiver is checked against no list, drops every labelled event. Each statement that reads
`loom.tasks` or `loom.task_events` takes the filter or has an exemption with its reason
(`tests/unit/test_task_per_item_reads.py`).

### Questions

`question.ask` and `question.answer` store lines too (`stores_lines`), settled for the
readers of the namespace that owns the question's inbox.

- **Asking.** A question asked after a per-item read takes the ask's line. A kept
  question also names its `readers` (a third column, `Array(String)` in ClickHouse and
  `text[]` in Postgres): its person and the token subject that asked it, spelled
  `sub:<subject>` (`per_item.poster_reader`). A row or event whose `readers` is set is
  served, listed and counted only to a request whose identities it names: the identities
  it holds a kept line by (`labels.line_holders`) and its token subject
  (`per_item.identities`). A labelled question names no reader and is left out by its
  items, as a labelled line is. A question is for a person to read, so the ask settles
  its line with `for_person`: a withheld outcome, which a writer with no person reaches
  past `write_label_max_items` and only that writer's own identity would read, is refused
  422 `per_item_label_over_limit`, `cause: label_limit`, before anything is stored. Every
  event of a question carries the question's readers, and an event with no line of its own
  takes the question's.
- **Answering.** An answer that carries items, the question's or the answerer's own,
  records no decision, since a decision carries no line. Its words meet the blacklist of
  the question's namespace first, as a decision's do, and it closes the question with its
  choice, text and note in the outcome (`questions.HELD_OUTCOME_KEYS`). The row keeps its
  line and readers, so the question, and its `done` event, stay served to every reader
  they were: a kept question's row takes the items of an answer kept for its own holder,
  whose readers read it whole. Any other answer whose line is not the row's, kept for
  another identity or carrying items the question does not, names its item set in the
  outcome (`answer_set`) and, when kept, that identity (`kept_for`). A reader that holds
  no line by the identity it is kept for (`labels.holds_line`: one that does not act for
  the answerer), or whose check refuses `answer_set`, reads the outcome as
  `{"answered_privately": true}` (`per_item.question_outcome`, with the sets
  `per_item.admitted_answers` admits), and the poll's answer as `answered_privately` with
  no choice, text, note or time; a reader it serves reads the outcome without
  `answer_set`, and the rollback check matches `answer_set`. An answer that carries no
  item records its decision as before. `question.answer` takes `dry_run`
  (hidden on MCP), which answers `withheld` and stores nothing; the dashboard's answer
  dialog sends it once when it opens. A task read answers `kept_for_you` on a task whose
  line is kept for the caller, so the Tasks page and `loom questions` say where a kept
  question is kept.
- **Reads.** Every question statement that serves or counts questions
  (`server/tasks/store/questions.py` and its Postgres twins) leaves out the rows whose
  readers leave the caller out, in the statement (`LeftOut.readers`). The one exception is
  the sixth-question limit's read (`open_for_run`), which counts every open question of
  the run; its refusal names only those the caller is served. `task.counts`' question
  counts first read the item sets of the open labelled questions (`question_line_sets`)
  and bind those the caller's check refuses (`LeftOut.sets`, or `every` past
  `TASK_COUNT_SETS_MAX`), so each group stays one row. The run board's open questions are
  grouped by item set (`line_set`; a run holds at most six), and `per_item.counted_groups`
  drops the refused sets. The worklist lists through `per_item.listed`. The inbox counts
  subtract the hidden rows with the refused labelled lines, and a webhook notice drops
  every event that names readers.
- **Retries.** Only the call that stores a question or an answer answers `withheld`,
  `withheld_from_readers` and `applied`; the stored row does not keep the outcome's
  reason, ways forward or items, so a retry of the ask's idempotency key and a poll answer
  the question as stored.
- **Erasure.** `readers` names a kept question's person, and a user erasure deletes every
  version of a question whose readers name the user, as it deletes one addressed to them
  or posted by their token (`predicates.QUESTION_PEOPLE` and its Postgres twin): a
  personal agent's question kept for its person goes with that person. Its events, whose
  `readers` name the person too, go with the user's own events
  (`predicates.TASK_EVENT_PEOPLE`). An answer kept for its answerer names them only in
  the answered version's `kept_for`: the step reads those questions
  (`predicates.QUESTION_KEPT_FOR`) and deletes every version by id, so the question does
  not read as open again, and the census counts the answered versions.

## One current version per key

A memory key, a record key and a memory id are each one logical row across a target and
its shadow. A write reads the key's live versions under both names (`labels.key_pair`,
`labels.record_pair`; one statement over the two names, the only read of a shadow that
does not take the label condition) and splits them by the request's label scope
(`server.memory.domain.labels.Pair`): `served` is the newest version the scope admits,
under either name, and `hidden` holds the rest. After a rollback both names may hold a
live version; the newest served one wins.

- **Compare.** The pin and lock guards, `if_match_sha256` (`absent` matches when nothing
  is served), `memory.record.write`'s `if_record_version`, the row's version, expiry,
  `created_at`, entities and the reply all read `served` alone. A hidden version is never
  compared, inherited, counted or named: the answer over a key whose only version is
  hidden is the answer over a key with none.
- **Union.** A keyed write stores its own label with the served version's entries and
  removals added (`labels.stored_label`), so a revision reaches no reader the text it
  replaces did not; a write that computes no label (a server-internal one) stores the
  served version's. `memory.consolidate` stores the union of its merged rows' labels.
  The union selects the name the row lands in. That union carries no item set, so a
  consolidation reads its candidates under the per-item mode `none` and merges no row
  whose label carries items.
- **Supersede.** Once the new row is stored, each live version under the other name is
  tombstoned with its vectors and chunks (`labels.supersede`, `source_trace`
  `superseded:label`). The tombstone sends no webhook, writes no audit row and refuses no
  value. Writing first means a crash between the two leaves two live versions, which
  reads resolve by the served one; the reverse order could remove a version without its
  replacement. A record write supersedes the active records under both names; one served
  under the shadow is superseded without folding its fields into the new record.
- **Delete.** `memory.delete` deletes the served version and then the version under the
  other name (`source_trace` `deleted:label`). With nothing served it deletes the hidden
  versions and answers as for a missing key. The `agent="*"` fallback runs over served
  versions alone. `memory.unpin` answers a missing key when nothing is served.
- **Own writer.** `memory.update_by_id`, `memory.delete` and `memory.unpin` also admit the
  caller's own versions (`label_scope.OWN_ACTOR_COLUMNS`: the `actor` column of
  `loom.memory`), so the writer of a row its reach no longer admits may revise or delete
  it. Reads never take this clause: the writer still cannot read the row.
- **Ids.** `namespace_for_id` maps each stored namespace to its target, authorizes the
  target and returns it, so an id held under both names resolves to one namespace; the
  fetch then applies the label condition.
- **Names.** The key lock and the document source claim hash the target's name, so a
  write to a target and one to its shadow serialize on one name, and a build that never
  writes a shadow takes the same name. Blacklist patterns are looked up on the target,
  and `blacklist.sweep` reads both names through the caller's scope.
- **Promote.** `memory.promote` refuses a labelled source row (422 `labelled_row`):
  `loom.shared` carries no label column, so the copy would reach readers the label
  excludes.

## Working memory

`working_memory.set`, `working_memory.append` and `working_memory.replace` take the label
fields but `derived_from`, and compute the block's label once, before the block's lease
(`labels.label_for_write`, then `labels.record_write`). A block whose label names a
namespace is stored in the target's shadow, so a hook's note written after a restricted
read reaches only readers of that read, `context.pack` included. A block has one head
across the two names:

- **Read.** A get reads the block's newest row under each name (`_block_rows`, the pair
  read that does not take the label condition) and serves the newest one the request's
  scope admits, a live row before a tombstone of the same version; a tombstone served
  reads as a missing block. A render and the scratchpad reads keep, per block, the newest
  row the condition admits (`LIMIT 1 BY` after `FINAL`) and drop it when it is a
  tombstone. Each served block is noted with its label columns, so a run that reads a
  labelled block carries its label into its record, and no reply names the shadow.
- **Write.** Under the block's lease a write reads both rows and builds on the served
  head alone. `set` stores its own label; `append` and `replace` keep the head's text, so
  they store the head's label with theirs (`labels.stored_label`), and a label set that
  union makes is stored before the row. The row lands under the name its label selects,
  and a live row under the other name is tombstoned at the row's version in the same
  insert; a reader admitted to one name alone then reads the block as missing. A hidden
  head is tombstoned, never merged: a writer who cannot read it starts from the head it
  is served.
- **Delete.** `working_memory.delete` tombstones the block under both names. With no
  head served it still removes a hidden one and answers `deleted: false`, as for a missing
  block.
- **Postgres.** A write locks the block's row under the target first, so writes under
  either name queue on one row, then stores the row under its name and deletes the
  other name's row in the same transaction; a label set the union makes commits with the
  row. The boot copy from ClickHouse carries the label columns, and leaves out a shadow's
  blocks while an erasure of its namespace is unfinished, as it does the namespace's.

A label that holds a person's entry makes the block that person's (`user_id`), as for a
memory write.

## Declassify

`governance.declassify` removes namespaces from the labels of selected rows of one target:
by `items` (`memory`, `working_memory` or `document`, each by its id: a memory id, the
hash of a block's key, a document's address hash, so an id never names a row's content),
by the `run` that wrote them (`''` for the rows written in no run), or by a `filter`
(tags, `source_class`, writer, run, a time range, and `lapsed` for rows carrying a removal
entry that lapsed). It rewrites the three tables a labelled write stores rows in: `memory`,
`working_memory` and `documents`. The other labelled tables keep the label columns of the
head they are built from, so no selection finds a labelled row there
(`server/memory/store/declassify.py`, `NOT_REWRITTEN`).

Every call is first a dry run (`dry_run` defaults to true). It answers the count, the
title of each row the caller's own label scope admits (at most 50), the other rows grouped
by how many of their label namespaces the caller does not read, the namespaces dropped,
and `preview_sha256`. The hash covers the target, the selector, the entries dropped and
each selected row's table, key and version, never counts or titles. A confirm sends the
hash back; a selection that changed since is refused 409 `PRECONDITION_FAILED`, reason
`preview_changed`. A selection past `declassify_rows_max` rows (100 by default) is
refused 422 `SCOPE_TOO_LARGE`. Under the Postgres memory authority the selection reads
memory heads, working-memory blocks and document heads from Postgres: the versions a
rewrite holds each row to. A row's written time, which the time range and the lists read,
is its version's write: a memory's or a block's `updated_at`, a document's `ingested_at`.

Who may drop a namespace:

- the caller is a person: a bot or service token is refused 403;
- the caller reads the namespace, else it answers as a missing namespace (404);
- the caller holds its [declassify role](#declassify-role), else 403 naming the role.

A lapsed filter with no namespace named drops the lapsed namespaces whose role the caller
holds; with none it answers an empty selection, never whether lapsed rows exist. A drop
removes only the current incarnation's entry and its removal entries: a person's entry, an
entry of an earlier incarnation and the label's item set stay.

A confirm stores each new label set first, then rewrites each row through its table's
writer: under the target's shadow while the label still names a namespace or carries
items, under the target once it holds neither, with the version under the other name
retired, so the key keeps
one current version. A memory row that stays keeps its vectors and chunks, relabelled; one
that moves is queued for embedding, as a copy is. A document that stays is stored again
with its chunks relabelled; one that moves goes as `knowledge.move` moves it, and a
document a source sync owns refuses. The confirm lowers each dropped removal entry's
`est_rows` by the rows rewritten that carried it, and never clears one: the label upkeep
worker's count does. A rewritten row keeps its writer as its actor, and the audit row and
the journal record name who declassified it. The actor names who wrote the content, so the
writer of a memory row left in the shadow keeps its access to revise or delete it
(`label_scope.OWN_ACTOR_COLUMNS`), the declassifier gains none to content it did not
write, and the selection's writer filter and a listed row's `writer` go on naming who
wrote it. It is not atomic across rows: a row that fails stops the confirm and leaves the
rows before it declassified, and a row that changed after the confirm's selection was
read, or a document another write holds at that moment, is left as it was, so
`declassified` counts fewer rows than `count` and the next dry run shows it. A row counts
as rewritten once its new version is stored, also when retiring the version under the
other name, or queueing a moved row for embedding, then fails and stops the confirm. A
failed relabel of a row's vectors or chunks is logged and leaves them under the old label,
which serves fewer readers. The confirm writes one `governance.declassified` audit row
(the id of each row it wrote, by kind, a digest of the selector, counts, never a title)
and a widening governance journal record for the rows it wrote (counts alone: the ids, up
to `declassify_rows_max`, are more than a journal record holds), also when a later row
failed, each counting those rows, and only then lowers the estimates, a failure of which
is logged. The selection and the reviewed confirm's read of the audit log decide what a
confirm does, so they read with the decision settings and sequential consistency. The
lists decide nothing and read with the default settings, but their reads of the label sets
and of what waits for review (the `labelled_output` kind, the `namespaces` view's
`pending` and the backlog) read with sequential consistency, as a read after the caller's
own confirm does.

With `reviewed` and a `run` (`''` for the writes made in no run), the call marks the
target's Declared complete writes of that run reviewed as they are, which rewrites
nothing; the target's admins and its declassify-role holders may. Its hash covers each
write's time, its memory id or document source, and the document revision it stored. It
marks at most 10,000 writes since the run's last review, whatever `declassify_rows_max`
says; more are refused 422 `SCOPE_TOO_LARGE`. An op's audit row is an unawaited insert
stamped before it lands, so of two writes the newer can land first: the review reads only
the writes stamped a minute or more before it, by when every such write has landed, and
a later write waits for the next review. Its audit row is the review: it records the time
of the newest write the hash covered (`reviewed_through`), and a write is reviewed when
it is no later than that, never when it is earlier than the review itself, so no write
the review did not read counts as reviewed. A failure to write that row answers an error
rather than a review that settles nothing.

### Labelled outputs

`governance.labelled_list` is the dashboard's Review queue → Labelled outputs:

| view                | caller                                | answer                                                                                                                                                  |
| ------------------- | ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `namespaces`        | any viewer                            | the label namespaces whose declassify role the caller holds, and the targets it administers or holds the declassify role of, each with its waiting runs |
| `rows`              | the label namespace's declassify role | the rows labelled with it, in the targets the caller reads, with the items each write cited                                                             |
| `removal_lapsed`    | the namespace's declassify role       | the rows carrying a removal entry of it that lapsed, with why                                                                                           |
| `target_counts`     | the target's admin                    | how many of its rows the caller does not read                                                                                                           |
| `declared_complete` | the target's admin or declassify role | its writes declared complete, with the namespaces their runs read that the label left out                                                               |
| `external_content`  | the same                              | its writes of external content by writer and day, and one writer's day                                                                                  |

A title is served only for a row the caller's own label scope admits, and a row's id
never names its content; a label namespace or a cited item is named only when the caller
reads it, and the rest are counted. A Declared complete row names the namespaces of its
label whose declassify role the caller holds, which its Declassify drops. Removal lapsed
lists a row for an entry that lapsed in the row's own target: one entry can lapse in one
target, where the default label was narrowed, and still hold in another. The audit log is
read by namespace, from at most 90 days back: one target, a page's targets, or the review
targets the `namespaces` view lists. The `namespaces` view runs a fixed number of
statements whatever it lists. Its `pending` counts what each role reviews: a label
namespace's runs of labelled rows, a target's runs of Declared complete writes. A row's
cited items are those its last `memory.set` or `knowledge.upsert` sent. They are read
from the page's oldest version, then, for the rows whose write that read did not find,
from when what they hold was first written (a memory's key, a document's revision), so a
later version of the row, such as a declassify, keeps them; a row last written by either
op more than 90 days ago shows none.

A row kept or withheld from per-item reads is listed as any labelled row is where its
label names a namespace: in that namespace's `rows` view, untitled to a caller its kept
entry does not admit, and in its target's `target_counts`. A row whose label names no
namespace, only its items and its kept entry, is in no view: Declassify drops namespace
entries, never an item or a kept entry, so no declassify-role holder could act on it, and
its person or writer identity reads it where it was written.

With `declassify_review` on a target, the worklist kind `labelled_output` lists one item
per run of its labelled rows to each label namespace's declassify-role holders, however
many of the run's label sets hold that namespace, waiting since the run's oldest such
row, and one per run with Declared complete writes since the run's last review to the
target's admins and declassify-role holders. A memory row or a block waits from its
version's write (`updated_at`), so a later version of it restarts its wait: a revision, a
lock, or a declassify of another of its label namespaces. A document waits from its
revision's ingest. A working namespace lists none. Each read of the waiting runs takes
the longest waiting first up to a bound, and the read of the review targets' label sets
stops at one too, as does the read of the org's label namespaces and shadowed targets,
where a shadow's person entries take one place however many people they name; past any of
them the kind answers `capped` and its count is a floor. Each `label_upkeep` pass first
counts the items of every org, whoever reviews them, and the age of the oldest
(`loom.governance.labelled_awaiting_review`, `..._oldest_s`), in at most half of the
pass's time, so the recount of the removal summary always has the rest. The gauges
publish a whole sweep of the orgs: one the pass's share does not finish goes on in the
next pass after the last org counted, and one left unfinished for over an hour starts
again. The gauges are reported for an hour after the last whole sweep, so while a sweep
takes longer they are absent and `LoomLabelledReviewBacklog` has no data. An org whose
count fails is read once more while the pass's share has room; one still not counted is a
failed leg of the pass, so one that keeps failing shows in the worker's failures, and it
ends its sweep, which publishes nothing, as a sweep missing an org would read as a smaller
backlog; the next pass starts a new sweep.
`LoomLabelledReviewBacklog` fires once one has waited 7 days. `whoami` answers
`declassifies: true` only to a caller with labelled outputs to review.

A read served a labelled row (`memory.get`, `memory.get_by_id`, `memory.list`,
`memory.bulk_get`, `knowledge.get`) answers its `label`: the label namespaces, whether
the label holds a person's entry, and the lapsed removals whose namespace the reader
reads, each with why.

## Erasure

A namespace erasure names each namespace's shadow beside it (`saga_steps.erased_scope`),
so every namespace step and census count reaches the shadow's rows. Its first step,
`namespace_incarnations.bump`, records each named namespace's new incarnation: the second
the erasure was recorded, in nanoseconds, also the row's version, so a resumed run writes
the same row and a replayed older erasure never takes a newer one back. A label entry of
an earlier incarnation is then held by no reader, whatever later steps leave.
`label_state.delete` deletes the namespaces' label sets and removal entries and the named
namespaces' label settings, so a later owner of the name inherits none, and the item sets'
rows of each erased mirror, so every label set that carried one of its items loads short
and is read by no one; `pg_label_state.delete` deletes the Postgres twins. A privacy
removal's whole purge of a document retires each item set that holds it and then deletes
the item rows that name it, by its mirror (`document_purge.purge_documents`, in Postgres
under its memory authority), so every label set that carried it is read by no one, even
once a document is written at the address again and a write cites it
([per-item entries](#per-item-entries)); a purge below a live head keeps them. A row of
another namespace labelled with an erased namespace's earlier incarnation, or carrying a
removal of it, is held by no reader once the incarnation moves: it is served to no one,
and stays stored until an erasure of the namespace that holds it. `namespace.delete`,
which keeps the data for a restore, moves no incarnation. A user erasure deletes the label
sets that hold the user's person entry, plain, kept or in a bot's form, in any case, in
both stores; a run's read of a person entry names that person among its `subjects`, so
the same erasure reaches it. A run's item reads go with their mirror's namespace erasure,
the user erasure of a person they were read as or for, and their session's erasure; a
privacy removal's whole purge of a document deletes the item reads of its address, by
`item_bloom` in ClickHouse and by `run_read_items`' namespace index in Postgres
(`pg_run_read_items.delete` takes the other scopes there).

## Rolling upgrades

During an upgrade a build that does not know the columns writes version rows without
them. Before any build writes a removal entry or a default label, every live build carries
the columns and reads the settings (`label_scope.LABEL_READER_MIGRATION`), so an older
build answers a namespace with a default label as missing instead of serving it. A write
whose label names a namespace waits until every live build stores labels and reads shadows
through the label condition (`label_scope.LABEL_MIGRATION`); until then it is refused 503
`OVERLOADED` with reason `rollout_incomplete` and `retry_after_s` 30, and nothing is
stored. A write whose label only removes namespaces waits for the reader migration the
same way. A build before this one leaves every shadow out of each read, so it never serves
a labelled row.

A token from a build before this one names no credential kind, and its writer rules are
read from its other claims; a build before this one ignores the `ck` claim. Such a build
admits no person entry, so it serves no row that carries one, and reads no person's run:
turn `label_person_writes` on once every replica runs this build, since an older one
stores a person's write there without its run's reads. A user erasure that a build before
this one runs finds only the plain person entry, so it leaves a label set that holds the
user's entry in a bot's form, which a write of this build stored, and its census does not
count it: run a user erasure that ran during the rollout again once every replica runs
this build.

A build that does not compute write labels names the label fields in `ignored_args`
(`labels`, `derived_from_run`, `derived_from_complete`, and `derived_from` on the memory
writes) and stores the write unlabelled. Its answer has no `label_checked`, so the SDKs
report the fields as not applied (`server/operations/applied_fields.py`).

A build before `label_scope.DERIVED_LABEL_MIGRATION` drops the label columns of a derived
row it rewrites: an entity summary, a community, a thread, a link, a facet or a
derivation record. Until every live build runs it, a derivation leaves out every row that
carries removals, so no derived row needs them.

A build before `label_scope.PER_ITEM_LABEL_MIGRATION` reads a label set by its entries
alone, so it would serve a row whose label carries items to every reader those entries
admit, and a build before `label_scope.PER_ITEM_WRITE_MIGRATION` reads them but stores its
own revision, consolidation, declassification or copy of such a row without them:
`loom doctor --rollback-to` refuses a rollback below the second while a shadow row's
label set carries items, and under the Postgres memory authority while any label set
carries items.

A build before `label_scope.PER_ITEM_MIGRATION` records no item read: until every live
process runs it, no process records one. A mirror that a write's run or cited run read,
with no item entry of that mirror under that run, is named in `mirror_without_items`; one
only a bot's token run read is not ([per-item reads](#per-item-reads-and-attribution)).
`isolates_contexts` is refused until then, and the tokens of a bot registered with it are
refused by that build until they expire (`loom doctor --rollback-to` names each such
bot).

A write that per-item reads attribute is stored only once every live process records
item reads and reads a label set's items (`PER_ITEM_MIGRATION`), every live process's
person erasure tells per-item rows apart (`PERSON_PER_ITEM_MIGRATION`, in
`server/erasure/domain/per_item_rows.py`), and every live process keeps a row's items on
each write over it (`PER_ITEM_WRITE_MIGRATION`, a migration with no statement), three
marks of separate migrations (`labels.per_item_ready`): until all three hold, it is
refused 503 `OVERLOADED`, reason `rollout_incomplete`, and nothing is stored. A build before this one names `per_item_outcome` in `ignored_args`, on the
bulk ops too, where it is a top-level field.

A build before `label_scope.LINE_PER_ITEM_MIGRATION` (migration 409) reads a task row,
a task event and a run board row without their line, so it would serve a kept line's
text and copy a row forward without its line: a task or run board write whose line
carries an item is refused 503 `OVERLOADED`, reason `rollout_incomplete`, until every live
process runs it, and nothing is stored. `loom doctor --rollback-to` refuses a rollback
below it while a task, task event or run board row carries a line with items
(`rollback_task_lines`).

A build that does not label working-memory blocks reads and writes a block under its
target alone and serves no shadow row: its write over a block stored in the shadow starts
from the target's row, and a reader of both names is served the newer of the two.

`ops.capabilities` and `GET /v1/auth/whoami` answer `write_labels: "enforced"` once every
live build stores labelled writes, and `"pending"` before: a client that must not store a
derived write unlabelled holds its writes until it reads `enforced`
([upgrades](../operations/upgrades.md)).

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
