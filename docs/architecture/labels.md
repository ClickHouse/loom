# Labels

A row written from reads of other namespaces is a row a reader of its own namespace may
not be entitled to. A label says what a reader must hold to read such a row: the
namespaces it was derived from, each under the incarnation it was read in, and the people
whose own reads it holds. This page describes the storage, the names, the read-side
guards, how a write's label is computed and how a labelled write is stored and served:
in its target's derived shadow, only to a reader who holds every namespace it came from
([storing a labelled write](#storing-a-labelled-write)). A namespace whose settings name a
[default label](#default-label) is served only to a request that reads every namespace the
label names (`server/core/label_scope.py`, `server/auth/namespace_labels.py`).

## Derived namespaces

A labelled row is stored in its target's derived shadow, `<namespace>~derived`
(`naming.shadow_of`, `is_shadow`, `target_of` in `server/core/naming.py`). Every name that
ends in `~derived` after at least one character is reserved, so the shadow of an older name
that holds a `~` is reserved too, as mirror (`acl-<24 hex>`) and code store (`crs-<24 hex>`)
names are: no request, token, grant or registration may name one
(`naming.RESERVED_REFUSED`), and the default namespace setting refuses one. The gate
refuses a request that names one with that refusal before any grant is read, and an
org-wide read or export leaves shadows out (`naming.reserved_name_sql`). An instance
export, which carries no label, refuses a namespace whose shadow holds a live memory or
document, or a deletion refusal, instead
([every rewrite carries them](#every-rewrite-carries-them)). A model endpoint treats a
shadow as restricted, whatever the directory says
(`server/llm/endpoint_posture.py`).

A shadow sorts apart from its target by its namespace, so no label column joins a sort key
and a namespace's scan never reaches its shadow's key range. Org-wide reads leave shadows
out through `naming.not_reserved_sql`.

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
`label_set_id` and `reach_removed` (`label_scope.DEPENDENT_TABLES`): `chunks`, `chunk_ivf`
(the coded copy of chunk vectors), `memory_embeddings`, `memory_chunks`,
`conversation_embeddings` and `memory_record_fields`. The version histories
`memory_versions`, `memory_record_versions` and `session_brief_revisions` carry the head
columns their views copy (`label_scope.LABELLED_HISTORY`).

A table of rows built from several rows by a worker or a sync step is listed in
`label_scope.DERIVED_TABLES` with how its rows keep their sources' labels (see
[Derived rows](#derived-rows)). Every other table the erasure census knows as holding
content is listed in `label_scope.UNLABELLED_TABLES` with the reason it needs no label:
promoted copies, the graph index copies `chunk_vectors` (with `chunk_vectors_2` to `_4`)
and `memory_vectors` (each candidate is read again on its base row, and no shadow is
indexed), the code index,
ledgers, caches and the parts of a document read through it, among others.
`tests/unit/test_label_table_census.py` fails for a content table in none of the four,
and for a labelled table whose columns `schemas/schema.sql` lacks.

`memory.promote` and `memory.move_to_team` copy no labelled row out of its namespace, which
they would store as it is. The copy would be stored in the destination itself, whose reads
check no label set, so every reader there would be served it. A removal the row carries was
judged for the readers of the row's namespace, and can be wrong for the destination from
its first read: an `everyone` removal says that every reader of the row's namespace reads
the removed one, which the readers of a public destination need not. The destination's
summary lists none of the row's removals either, so none of them would lapse there.
`label_scope.copy_widens` decides, and `refuse_labelled_copy` in
`server/memory/domain/labels.py` refuses with 422 `LABELLED_COPY_REFUSED` before anything
is written: a row stored in a shadow, one that holds a label set or entries, and one that
carries a removal, unless the copy stays in the row's own namespace, whose summary tests
its removals. A removal of the destination itself is refused too. No reader of the
destination needs it, but a row that carries it is labelled, so the destination's
`namespace.snapshot` would refuse while an upgrade is in progress (`labels_not_in_release`).
Moving a private note that carries its team's removal into that team therefore answers 422.
`memory.promote` copies into `loom.shared`, which has no label column and so keeps no
removal: it refuses every one, its own namespace's included (`refuse_labelled_copy` with no
destination namespace). `memory.copy_to`, `memory.cross_promote` and a copy rule's run copy
a labelled row: they compute a label of their own for the copy ([lapsed
removals](#lapsed-removals)).

A copy rule's candidates are the source's own rows, read in the run's label scope. A
preview and an owner's run read in the caller's: a row whose removal lapsed for the caller
is no candidate, as for a missing row, so a preview never names it. A run with nobody
present reads in its owner's (`copy_rule_standing.owner_scope`, through
`namespace_labels.principal_scope`): a row whose removal lapsed is a candidate only where
`_gate_reads` admits one of the owner's kept claims to the removed namespace now, and
while the org's removals are past their bound no row that carries one is, so the run
copies no row its owner does not read. A scope whose removals went unread or whose gate
check could not be verified (`removals_unverified`) ends the run `failed`,
`standing_unverified`, before a row is read. A run a service account requests reads in the
requester's label scope too. Under the Postgres memory authority a newer head the scope
does not admit is no candidate either. A row of the source's shadow is never one, since a
rule never copies it. The `memory.copy_rule.run` row of every call counts the candidates
without naming them, so its counts over the source are answered only to a reader of the
source who holds every removal entry of it ([copy
rules](copy-rules.md#who-reads-a-runs-record)). A run's write reads its source again in
the run's label scope: a read that finds no row there, or another row under the key than
the one evaluated, such as a newer row of the shadow at the same identity, is `refused`,
reason `changed`. `memory.move_to_team` refuses a note stored in the home's derived shadow
that the caller is served, where its read of the home alone would answer it as missing;
one the caller is not served answers as missing. A row whose only label column is
`derived_from_run` is copied with that column cleared, since no read checks it, so the
destination's snapshot takes the copy.

`knowledge.move` copies a document's row, chunks and tables with every column
(`build_document_row`, `chunks.copy_revision`), so it moves no labelled document either. A
document that holds a label set, entries or any removal refuses the whole call with 422
`LABELLED_COPY_REFUSED`, which names every such document of the call (`labelled`), before
anything moves (`_refuse_labelled` in `server/knowledge/app/move.py`). A removal of the
destination refuses too, as on a memory copy: on a document's copy it would leave the
document out of the destination's pushed and repository sets, answer its tables as missing
to a source profile's dictionaries and leave it behind in the destination's export. The
move reads only the namespace it names, never its derived shadow, so a document stored
there answers `not_found`. A moved document keeps `derived_from_run`, which no read checks.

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
restamps, with the restamped field rows; session briefs; report versions; and the
working-memory blocks the first boot under the Postgres authority copies. A row with a new
key takes the defaults, but a document written with `moved_from` takes the label of the
document it replaces, which is in the same org and namespace, and the new key of a
`memory.move` takes the label of the row it renames, its item set included, so a row of a
derived shadow is renamed within that shadow and served to no reader the old key did not
have; a move that overrides the value, tags or entities joins the mover's label to it
(below). A build that knows the columns therefore keeps a label a later build wrote through
its own appends, replacements and deletes. A working-memory write instead stores the label
it computes, with its head's added when it keeps the head's text
([working memory](#working-memory)).

A move without a `value` writes the row's own text. Over a version of the new key whose
label carries items, it keeps the outcome of the row it renames, never the one the mover's
own reads would settle: kept for that row's person when it was kept, labelled otherwise. A
move whose row would then hold another kept entry, or none in place of one, is refused 422
and stores nothing (`labels.CARRIED_OUTCOME_TEXT`), and its outcome is counted nowhere
(`labels.record_carried`). A move with a `value` writes the mover's text, which can hold
what the mover's runs read, so it is labelled as `memory.set` labels a revision of the row
(`write.rewritten_label`): the mover's label, computed from those reads, with the row's
entries, removals and items joined and the outcome settled again over both labels' items
for the mover, then settled over the version of the new key it is served as any labelled
`memory.set` is, and counted as a write its own reads settled. The label leaves out the
row's `derived_from_run`, since the text is the mover's, and is refused as `memory.set`
refuses it: 422 `label_too_wide` where the mover's reads widen the row past the limit,
`person_entry_user` for a row of another user than a person entry names,
`kept_beside_shared` or `row_key_held` at the new key, `per_item_label_over_limit` past
`kept_label_max_items`, 503 `derivation_pending` or `rollout_incomplete` while the label
cannot be computed; such a refusal is counted as the write's own, as `memory.set` counts
it (`write.outcome_counted`). The move retires its row for the new one, which `memory.set`
never does for a row it keeps for one person or files under one: it stores such a row
beside the version every other reader reads. So a move whose row would land under
another user than the one it renames (a person entry, from a bot reading for one person,
files it under that person), or hold other kept entries (kept for the mover or withheld
for its writer where the row is not, shared where it is kept), is refused 422 and stores
nothing (`labels.refuse_renamed_readers`), checked on the label the row would store,
under the user it would land under, once the version at the new key has settled it:
redirected to a row only one person reads, every other reader would lose the fact at
both keys. A person entry alone changes neither: a bot reading for the person whose row
it moves labels the row with their entry and leaves it under their user, which
`memory.set` over the key stores in place of the row too. The old key's redirect names the
row it points to as stored: the new row, or on a merge the row the write merged into. Where
that row's label is narrower than the moved row's, the redirect takes its label columns
and is stored where that row is (`move._redirect_source`), so it is never written under a
label set no row was stored with. The redirect states the moved row's text and names the
other row, so it carries the removal entries of both (`move._joined_removals`): a reader
that a lapsed removal of either leaves out reads neither the redirect nor the row it
names. A row of the moved row's label set that carries a removal entry the moved row
does not, such as a value written from a read of a namespace granted to the public, gives
the redirect that entry under the moved row's name and label. Under the moved row's name,
its vectors take those columns too, or are retired where that fails. Where they can be neither relabelled nor retired,
the move fails with its writes standing: the new row, the redirect, the moved row's chunks
retired and its edges moved, so a retry answers 409 `ALREADY_REDIRECTED`. The moved row's
version under the target is tombstoned in the same insert, as `memory.set` tombstones a
key's version under the other name than the row it stores (`labels.SUPERSEDED_TRACE`, with
no webhook), and the redirect is written over the identity's version of the old key in the
shadow, a deleted one included. A reader of the moved row who does not read that label
then finds the old key missing, with `follow` or without, as after `memory.set` of the
text over it, and is sent no id; the row's readers follow the redirect. A row merged into
with no label keeps the redirect under the moved row's label: every reader of the moved
row reads it. Where the identity holds a kept version of the old key in the shadow, which
`memory.set` never writes over, a move whose own label narrows the row is refused before
its write, as `memory.set` of that label at the old key is: 422 `kept_beside_shared`, or
`row_key_held` for a caller who does not read the kept version
(`move._refuse_redirect_beside`). Where only the version of the new key the caller is
served narrows it, the kept version stays, the old key holds no redirect
(`redirected: false`), and the moved row is deleted as a move without a redirect deletes
it, its tombstone naming the new row so what rests on the old key follows it; a row locked
`no_delete` is then refused 423 `LOCKED` before the write, uncounted in the write outcomes
as the move's other lock refusals are. A version of the new key the caller does not read
narrows nothing, as `memory.set` joins only the version it serves. Each of these depends
on a version the caller may not read: the refusal, `redirected`, and what the deletion in
place of a redirect does, the `memory.tombstoned` webhook to the target, the vectors,
chunks, procedure run ledger and typed record `_retire_derived` retires, the consolidated
summaries `_retire_summaries` judges, and which statements run. Together they tell the one
bit `row_key_held` tells after `memory.set`, which this design accepts. A decision,
requirement, hypothesis or experiment keeps its record only beside a row of its namespace,
so the move's `memory.set` refuses such a row, moved with or without a value, a kind row
already in the shadow included, whose label, joined with that of the version of the new
key the caller is served, would store it in the shadow:
422 `label_too_wide` with cause `record` (`MemorySetInput._kind_row`), naming the label's
namespaces, or none where restricted documents' items alone store it apart, whatever a
kept version of the old key would answer. A move that changes such a row's type or drops
its `decision` tag is refused the same while it keeps a redirect, which keeps the row's
type and tags. With or without a redirect, a move of any row, other than
one kept for one person or withheld for its writer, whose label would store
it in the shadow over such a row of the namespace at the new key that the
caller reads is refused the same (`labels.retires_kind_row`). The op takes
no declaration, so, as an ingest op, it stands on an implicit `labels: []`
when no run of the request recorded a read: a bot that read nothing is not
refused `derivation_required`, and its text takes the row's label alone. A stored label's
counters (`labels.count_stored`) name `memory.move`: `loom.write.label_declared_empty` for
such a move, and `loom.write.token_run_excluded` for a bot's move whose label left out
what only its token run read. A `tags` or `entities` override is labelled and refused as a
`value` is: the mover chose them, as a `memory.set` writer chooses those of a write it
labels whole, and they can hold what its runs read. A move with none of the three carries
the row's label. Either way a rename that adds no namespace is held to its row's width,
not to a lower `write_label_max_namespaces` set since the row was stored
(`MemorySetInput._renamed_label`). A move's dry run computes the new key's label as the
move does, storing and counting nothing, runs its redirect's refusals at the old key
(`move._refuse_redirect_beside`), a `no_delete` row's 423 included, and settles the label
at the new key as `memory.set` does (`write.refuse_as_stored`), so it answers the label
and redirect refusals its move would give. It reads the new key's versions under both
names in one statement and splits them by the request's label scope, as the write does, so
it answers what the move would, `row_key_held` included. The move removes an edge from the
old key only when no other live row there rests on it: another writer's, the writer's own
other version (its version under the target's other name, a kept version beside its shared
one), or a row its caller cannot read, which it reads with no label condition as private
work (`move._old_key_held`). A kept version and the shared one beside it can hold one
identity, so the move reads each name apart (`move._live_rows`): read together, the newer
of the two would stand for both, and a hidden one would hide the other. They can hold one
memory id too, so a lineage marker on the row's version under the other name counts only
when that version was deleted by the write that stored the row under its own name
(`labels.SUPERSEDED_TRACE`, `move._moved_across`). That deleted version is the row's own
and keeps no edge, though a replica whose history lacks the deletion, or under the
Postgres authority a head the history lacks yet, still reads it live (`move._OwnRows`).
The move's answer (`old_edges_kept`, and `rows_sharing_edges`, counted once per writer
identity, as `memory.list` counts a key's rows) counts only the rows the caller reads, by
its label scope and its read scope, so it names no hidden row: it answers
`old_edges_kept: false` when only such a row keeps the edges. The edges kept stay readable
at the old key beside its redirect (`memory.backlinks` lists its links out), so a caller
that reads `old_edges_kept: false` beside a live link out of the old key learns that some
row it cannot read rests there, though not which. That residual is accepted: removing the
link would take from that row what it rests on, which its writer did not ask.

Under the Postgres authority every read of a record head judges it by its writer's memory
row at the key (`pg_records._served`), and a record write's new record and field rows take
the columns of its own writer's row, which the write reads after the head
(`pg_records._WRITER_ROW`), whichever op writes the record, with the removals the op names
added. The head stores the columns its record was published with (`published_label`,
the object a `record.publish` entry carries beside the rows, `{}` for the defaults), which
no read judges it by: the closed version a write publishes of the head it replaces, and
the one a retirement publishes of each head it deletes, take them
(`pg_records._close_label`). A close is a copy of the version it closes, which the record
history keeps beside it, each judged by its own columns, so it reaches the readers that
version reached and no others. A writer's row that has lost a removal since (a
declassification, or a rewrite whose label kept none of the replaced row's) leaves the
closed version as hidden as the version it closes, as a memory row's earlier versions keep
their own labels; a removal the row has taken since is not added, since the version the
close copies stays served without it. A head a build before Postgres migration
`188_record_published_label.sql` wrote stores none, and its close takes the columns of its
writer's row as it is at the close, which a write and a retirement read with the head
(`pg_records._WRITER_LABEL`), until the record relabel below stores on it those of the
projection's row of its version. A restamp's head stores the columns of the version it
rewrites, which its row carries, and a head the first boot copies those of the ClickHouse
row it copies. A head `loom reconcile` sends again takes those of its writer's row, which
it then stores: it is sent above the projection's newest version of the record when the
projection holds no active row of it, and at the head's own version when the projection's
active row of it is that version with other label columns than its writer's row or than
the head stores, as a restore of one store can leave them. Both record tables keep the
last row inserted of a version under `FINAL`, with which `memory.record.query` and
`memory.record.history` read them, so the row sent again replaces the other; a head whose
row already carries both is not sent. The closes the first boot's copy of the heads
publishes, and those `loom reconcile` sends, take the columns of the ClickHouse row they
close.

A published version keeps the label it was published with, which can differ from its
writer's row. A writer's row that takes a removal after its record was published leaves
the published active version as it was, as does a build whose record jobs carried no
label, whose versions carry the defaults, until the record is written again, the record
relabel below reaches its head, or a `loom reconcile` after a restore covers its key (one
written since the restore point) and sends it again. While the record's head stands,
`memory.record.query`, at present and at a past time, and `memory.record.history` still
leave it out for a reader that row hides: a query at present hydrates its page from the
heads, which judge each by its writer's row (`pg_records.heads_by_ids`), a record history
checks the head's writer's row (`pg_records.hidden_heads`), and a query at a past time
judges the record in its statement by ClickHouse's copy of that row, after the barrier
(`record_query._read_now`, `_HIDDEN_BY_WRITER`). A decision version read by key and id
(`records.decision_record_versions`) is read from the head when one holds it, judged by
that row (`pg_records.heads_of_pairs`), and the history read of the versions no head
serves leaves out each one whose head that row hides, which the history holds active too.
A decision's view in a knowledge read (`decision_targets.reader_view`) reads no text from
the history in place of a head the head read left out, as under the ClickHouse authority
below. The search's records leg, the review queue's record kinds and the insights
mentor's record count judge such a version by its writer's row as the projection holds it
(`record_writers.writer_hidden`), as under the ClickHouse authority. The other reads of
the projection (the other counts, the history of a record no head holds) judge such a
version by the label it carries, and the decision reads of the history that take no
`FINAL` (`records._DECISION_HISTORY_VERSIONS`, `_DECISION_RECORD_HISTORY`,
`_FIRST_VERSIONS`) may judge a version `loom reconcile` or the record relabel sent again
by the copy sent first until a merge folds the two. A restamp copies the label columns of
the version it rewrites, so it publishes a version this build did not label with the
defaults it carries.

The record relabel walks every head once, so the versions published before the build that
labels record versions, and those published before their writer's row took or lost a
removal, take their writer's row's label without waiting for a write. The
`record_relabel` worker starts it once no process below migration 477
(`records_boot.RECORD_LABELS_MIGRATION`), the first file after the build that sends the
label beside the record rows, can still publish: the newest beat of such a process,
stopped ones included, which `loom.instances` keeps after the process is gone, is older
than a live window and the shutdown drain (`instances.read_below`). A publisher below it
would send a relabelled row again with the defaults at the same version, which `FINAL`
keeps as the last insert. The pass that starts the walk records the time on Postgres's
clock. A `record.publish` job enqueued before that time may carry no label, and the walk
sends no head whose version the projection does not hold yet, so a version such a job
landed after the walk read its head would keep the defaults: the walk skips the heads of
an org that holds a ready or running such job, from one read of the jobs per page
(`jobs.open_before`). Each pass reads heads in pages of 1,000 in (org, namespace, record
id) order, the order of the `records_id` key, and sends again at its own version each
head whose projection holds that version active with other label columns than its
writer's row or than the head stores, as `loom reconcile` does
(`records_boot.relabel_page`; `records_copy.republish` reads each again under its key's
record lock and sends it only when no write replaced it). A head that stores no label and
whose projection holds its version active with its writer's row's columns stores those
columns, which its version was published with, and is not sent: one statement for each
namespace of a page, under the keys' record locks, stores them on each such head still at
the version read and storing none (`records_copy.store_published`). One the projection
holds at another version, as while its job is pending, keeps none, since no row shows the
columns its own version was published with, and its close takes its writer's row's at the
close. After each page the pass records its cursor in the walk's row of
`loom.mode_step_passes` (`record_heads_labelled`). A pass starts no page with less than a
minute left, a restarted pass goes on from the cursor, and a page read twice sends only a
head whose row still differs and stores only on a head that still stores none. The heads
of an org that takes no work (suspended, deleting or deleted, or with no row in a cell's
required registry) are skipped too, and the cursor keeps both kinds of org. Once the walk
has read the last head, it walks each org it kept alone, from that org's first head, once
the org takes work and holds no such job, and drops one once it is deleting or deleted or
holds no head (`records_boot.next_round`), so one with no row in a required registry
stays kept until it has one; each page of such a walk reads 1,000 heads of the one org at
most. So a job the publisher never ends, one of a suspended org, whose jobs it does not
claim, or one ClickHouse refuses for a value of its rows, holds back its own org alone.
The row is marked passed only once no kept org is left, and from then on a pass reads
nothing. A shut cell gate holds the walk at its cursor. A writer's row that takes or
loses a removal after the walk passed its head leaves that head's version as it was, as
above.

A process below migration 477 that beats after the walk started, as after a rollback
below it, publishes its writes with the defaults, behind the cursor too, and enqueues
jobs after the time the walk recorded. A pass that finds such a beat while the walk's row
is not marked passed deletes the row, so the walk starts again from the first head, at a
new time, once no such process can still publish; the pass that would mark the row passed
checks once more just before the mark, so a pass that started before the beat, on any
process, finds it too, and a beat between that check and the mark counts as one after the
walk passed. Once the row is marked passed, the versions such a build publishes keep the
defaults until their record is written again, as above.

A ClickHouse restore takes back what the walk sent after the restore point, and nothing
else sends it again: the relabel writes ClickHouse rows alone and leaves each head's
`updated_at`, by which `loom reconcile` finds the keys written since the point, as it was.
So an applied `loom reconcile --restored clickhouse` deletes the walk's row unless the walk
passed before the restore point less the write margin
(`records_boot.relabel_after_restore`), and the worker walks every head again from the
first. Every process is stopped during a restore, so none holds the walk passed in memory.

Under the ClickHouse authority a record carries its label columns itself, and a record
write at a key stores the removals of its writer's memory row there on the record and its
field rows, so a read that leaves the row out leaves the record out too. A decision's
write and the requirement, hypothesis and experiment ops pass those of the row they wrote;
`memory.record.write`, which writes no row, reads them from the row, deleted or not
(`records._writer_removals`), and adds those of its own label ([typed
records](#typed-records)). A removal the row takes after its record was written leaves
the stored record as it was, so while the record is its key's active record,
`memory.record.query`, at present and at a past time, and `memory.record.history` judge it
by that row too, as the Postgres reads judge a head: they serve no version of a record
whose writer's row, its newest version at the key, deleted or not, the request's label
scope leaves out. `memory.record.history` reads the writer and key of the record asked,
then that row's label columns (`record_query.hidden_records`). `memory.record.query`
judges in its statement, before its `LIMIT` (`record_query._HIDDEN_BY_WRITER`), so its
page is that of a namespace that never held the record; the statement then reads the
schema's records and the namespace's writers' rows. Each reads them only for a request
whose scope leaves out rows of the namespace. It covers whichever
write gives the row the removal without that write touching the record: republishing the
record from each such write would have every memory write path find and rewrite the key's
active record. The decision reads, the search's records leg, the review queue and the
insights mentor judge the key's active record by that row too: the active records of a key
(`records.active_decision_records`), which decision trust, the worklist's people fields,
the conflict list's decision people and a decision's versions read, an active version read
by key and id (`records.decision_record_versions`), the records leg of `memory.search`
(`side_legs._search_memory_records`), the records the review queue's `returned` and
`people_lead` kinds are read from (`review_queue.queue_keys`, whose page and `total` the
worklist's decision count reads too) and the mentor's count of a namespace's active
records (`ProfileReads.active_records`) leave out a record whose writer's row, its newest
version at the key, of any type and deleted or not, the request's label scope leaves out.
The term is part of the record statement (`record_writers.writer_hidden`), added only for
a request whose scope leaves out rows of the namespace, where it reads the namespace's
memory rows at the keys once more; the records leg, which names no key, reads every memory
row under the names it reads within the search's agent, user and session bounds, which the
writer's row of each record it serves passes, and the review queue's page and the mentor's
count read every memory row under the names they read, the page at its one key when it names
one. A record pairs with each row of its writer's identity, under the namespace's name or
its derived shadow's, in the review queue's page, so without the term the shadow's row would
wait by a record whose writer's row in the namespace the request does not read. A decision's
view in a knowledge read (`decision_targets.reader_view`) falls back to the key's record
history only when the history's newest record is not active: an active one is a record the
read of the active records left out. The history answers one newest record a key across the
namespace and its derived shadow, so a newest record hidden under either name hides the key.
The record a decision key is judged by whoever reads (`records.judged_record_labels`), which
a decision strata report's stored figures leave out when it carries a label, carries its own
label columns joined with that row's, read in the same statement, since the reads judge it
by both: a declassification rewrites the row alone, so a record can keep a removal its row
lost. A record whose writer has no row at the key is judged by its own label. A record a
later write superseded is judged by the label it was written with, as a closed version is
under Postgres, and the other counts of the records judge a record by its own label.
`memory.record.conflicts` judges the two records a conflict row quotes the same way under
either authority, by their own label and by their writers' rows, in its one statement
(`record_query.record_conflicts`, [reading labelled rows](#reading-labelled-rows)).

The head-state hash leaves the columns out, so it reads the same on builds with and
without them. A namespace snapshot and an instance export carry a memory's entries and
removals ([Snapshots, restores and transfers](#snapshots-restores-and-transfers)). The
instance export carries no label settings: an export that selects a namespace whose
settings differ from the defaults refuses before it writes anything
(`instance_export.refuse_label_settings`), or the target would serve a namespace with a
default label to every reader.

## Label state

| Table                      | Key                                                      | Holds                                                                                                   |
| -------------------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `label_sets`               | `(org, namespace, label_set_id)`                         | a shadow's sets: the entries each set id stands for                                                     |
| `label_removals`           | `(org, namespace, removed_namespace, incarnation, rule)` | the removal entries a target's rows carry, one row each                                                 |
| `label_item_sets`          | `(org, item_set_id, mirror, source_uri)`                 | the items of each [per-item](#per-item-entries) label, one row per set and item                         |
| `label_items_gone`         | `(org, namespace, label_set_id)`                         | a shadow's per-item sets an item of which [left Loom](#when-items-leave), ids alone                     |
| `namespace_incarnations`   | `(org, namespace)`                                       | each erased namespace's incarnation, `0` for a namespace never erased                                   |
| `namespace_label_settings` | `(org, namespace)`                                       | a namespace's `default_label`, the bots a working namespace works for, who may declassify, two switches |

`label_sets`, `label_removals` and `label_item_sets` have Postgres twins with the same
keys; the first boot under the Postgres memory authority copies the label sets and removal
entries ClickHouse holds into them (`label_state_boot`), a label set with the rows of the
item set it carries in the same transaction, and on the last page the copy of its items
each [disclosure](#disclosure) names, which no label set carries. `namespace_incarnations` and
`namespace_label_settings` hold no content. `label_item_sets` is
`ReplacingMergeTree(first_at)` and the others `ReplacingMergeTree(version)`; the
[storage layout](storage-layout.md#the-clickhouse-tables) places them.

`run_reads` holds each namespace a run's content reads served, with its incarnation, the
people the run read as or for, and each mirrored document those reads served
([per-item reads](#per-item-reads-and-attribution)): what a write of the run is to be
labelled from. It is a `MergeTree` with a Postgres twin, where the item reads have a table
of their own (`run_read_items`); its rows expire after `run_reads_retention_days`, those
under a writer identity key after seven days when that is sooner, and it holds no content
([run reads](../features/runs.md#run-reads-and-parent-runs)). Nothing is written to it
until every live replica runs its migration. The first process to find that creates the
control key `run_reads:gate_opened` (`server/core/control_state.py`), which nothing
deletes. A process started later reads it: while that process cannot read the fleet, it
refuses a bot that can write when the key is held or cannot be read, rather than serve the
bot a read that goes unrecorded.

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

## Default label

A namespace's `default_label` names the namespaces every row of it is labelled with: a
request is served the namespace only while it reads each of them too. An org admin sets it
on a namespace with `namespace.register` and on a collection with
`collection.settings_set`. `namespace.get` and the collection list answer the settings as
`label_settings` (`label_settings.settings_out`), and so do both ops when the call sends a
label field; it is null while every setting holds its default. The names of the label the
caller cannot read are counted in `default_label_hidden` and never named.

### Setting it

A change of `default_label` or `working_for` answers a dry run first and stores nothing.
Its `label_preview` counts:

- the people who hold a grant on the namespace, directly or through a group (on a
  collection, a grant on it or on a collection above it); a bot (`sa:`) or an agent
  (`agent:`) granted there is not one;
- the people and groups among them who read every namespace of the stored label and not
  every one of the new label (`persons_losing`, `groups_losing`), each by what its own
  grants reach: only a namespace added to the label takes reach away, so a change that
  adds none judges every grant holder (`persons_judged`) and reads nobody's reach. Each
  person judged for a change that adds one is a read of what they reach, so at most 200
  are (`persons_judged`): the caller first, then by role, admins first. Past them more
  people may lose reach, and each granted group is still judged whole;
- the rows the change withholds (`rows_withheld`), the estimated rows of every removal
  entry of the namespace it lapses: those of a namespace taken out of the label, and the
  `everyone` and `org_readable` ones once the change lets the public reach the namespace
  as a working one ([lapsed removals](#lapsed-removals));
- the namespace's admins among the people losing reach, at most 20 by subject, with their
  total, who lose its administration too;
- whether the caller keeps reach (`caller_keeps`): false when the caller holds a grant
  here and loses reach by the same rule, its request judged by the gate's own check
  (`namespace_labels.holds`). The change is refused unless the caller reads each
  namespace it adds, so false means the caller's reach changed during the call;
- for a change that sets `working_for` to a new, non-empty list, what its bots then read
  there in their runs for people ([working for](#working-for)): the namespace's live rows
  the caller's label scope admits, its shadow's included, whatever read scope serves them
  (`working_for_rows`: memory rows, typed records and current documents), those the named
  bots did not write under their own names, every typed record included since a record
  keeps no writer (`working_for_rows_not_by_named_bots`), and the people whose own live
  consent lets one of the bots read as them (an org admin's group consent is not counted)
  and who are not among the grant holders above under the name they consented with
  (`working_for_delegators_without_grant`). The four reads run at once and read no person's
  grants. The consent read stops at 5,000 people, past which
  `working_for_delegators_capped` is true and the count is a lower bound. The three counts
  are null for any other change.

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
- 503 `BACKEND_UNAVAILABLE` with reason `label_reach_unread` (`retry_after_s` 5) when a
  grant that decides whether the caller reads a namespace the label adds could not be
  read;
- 422 `VALIDATION_FAILED`:

| Reason                             | When                                                                                                                                                                   |
| ---------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `label_namespace_unreadable`       | The label names the namespace itself, a reserved name, or a namespace the caller cannot read, in the same words whether it exists or not; only a name added is checked |
| `working_for_needs_default_label`  | `working_for` names a bot while the label is empty                                                                                                                     |
| `working_for_unknown_bot`          | A bot added is not an active bot of the org                                                                                                                            |
| `declassify_group_collection_only` | `declassify_role` names a group on a namespace that is not a collection                                                                                                |
| `declassify_group_without_grant`   | The group holds no grant on the collection                                                                                                                             |

A change that sets `working_for` to a new, non-empty list reads its counts and the bots'
consents in the dry run and again at the confirm. When one of those reads fails, both
answer a retryable 503 as any read does: `BACKEND_UNAVAILABLE` for a store that could not
be read (for the consents, `Loom could not read the consent now; retry`), `OVERLOADED`
for one too busy to answer. The confirm then stores nothing.

A confirmed change of any label setting is written through the governance journal
(`loom.namespace_label_settings`) and audited as `namespace.label_settings`, with the
fields it changed, before and after, the counts and the preview hash. It is the last
write under the namespace's account lock; document rules named in the same call are
stored after it, once it succeeds. A label write that fails fails the call with the rest
of what the lock covers stored, a new namespace's admin grant and the opt-out list's
audit row included, and the list's rewrite started once the lock is released. The call
sent again stores the label settings, after a new dry run when it also changed the
opt-out list: a new namespace's dry run hashes the admin grant the call stores, which the
retry reads back. MCP refuses every label field at field level with `OP_NOT_ON_MCP`, a
dry run's too: the dashboard's Governance tab and `loom namespace set` carry them.

`audit.list`, `erasure.export` and a snapshot's audit tail answer the
`namespace.label_settings` row as the settings are read back: each `default_label` list,
before and after, holds the namespaces the caller reads, in stored order, and
`default_label_hidden` beside it counts the others
(`label_settings_audit.scoped_label_subject`, with one viewer check for each name of a
read). The preview hash covers every name of the label, so a row that leaves a name out
carries it as its length alone, `{"chars": 64}`, the form an op's audit row keeps a field
named for a SHA-256 in, and `audit.list` answers the row's `row_hash`, which covers the
stored subject, as `''`. A caller who reads every name gets the row as stored, with its
hash. The call's own audit row (`namespace.register`, `collection.settings_set`) keeps
`default_label` as how many namespaces it names, and its ledger row and that row's digest
are built without it ([ledger arguments](security.md#secrets)).

The counts of the `namespace.label_settings` row name the admins who lose the namespace
(`admins_losing`, at most 20), as the dry run named them to the org admin who made the
change. A group's grant, or for a collection a grant on a collection above, can make a
person one of them, and `grants.list` names the group, or nothing, to a member. So
`audit.list` and `erasure.export` name them only to a caller who administers the row's
namespace (`restricted_access.administered_namespaces`, one admin check for each
namespace of a read whose rows name an admin). Any other caller gets `admins_losing` as
`[]` beside `admins_losing_total`, which still counts them, and no `row_hash` from
`audit.list`. A snapshot's audit tail names them to no caller, the namespace's admin
included: the tail leaves the server in a file. The preview hash covers no count, so it
stays whole beside the empty list.

### Reading a labelled namespace

The gate's last step, `namespace_labels.filter_reach` at the end of
`authz._check_authorized_claims`, admits a namespace with a default label only when the
request holds every namespace the label names: its caller reads each by its own reach
(`authz.claims_reach`), and under a narrowed audience the audience reads it too
(`authz.audience_withholds`). The default labels of those namespaces are not applied in
turn, so a cycle refuses nobody. The caller's own check of each runs once per request
(`namespace_labels.reads_memo`); the audience is asked at every check, since the gate can
check a namespace before it binds the request's audience. A check whose grant could not be
read holds nothing and marks the answer as the server's; a namespace the caller does not
read refuses the label whatever else could not be read.

- A caller who does not read one is refused in the words of a namespace that does not
  exist.
- A caller who reads them all while its audience does not is refused as an audience cut
  (`LabelWithheld`), and the namespace is noted as withheld with reason
  `labelled_namespace`. The coverage of `memory.search`, `knowledge.search`, the search
  fan-out and the context pack counts those namespaces under `withheld.labelled_namespace`
  (`reach.withheld_counts`), apart from the rows a read counts under `withheld.label`, so
  a namespace and its rows never add up to one number; a namespace the audience alone
  cuts is not counted, and only marks the legs partly searched.

Every request form passes through the step: `check_authorized`, `row_reach`,
`row_in_scope` and the cached gate. The op gate's fallbacks, an agent's own namespace, an
owner completing a registration and a repository member's write, never admit a namespace
the step refuses: the caller's own check can refuse before the step runs, so the op gate
takes it again before any fallback (`member_writes.authorize_op`). Every list of names a
read takes without asking the gate for each one leaves out each labelled namespace the
request does not hold (`namespace_labels.hidden_names`): the collections a request reads
(`sharing.readable`), so a member's namespaces, its `all_mine` fan-out and
`collection.list` too; the names an org-wide read leaves out
(`context.org_wide_read_hidden`, and `org_wide_read_shows` for one name), which
`erasure.export` and the audit log's list of the erasure rows under `-` share; an org
admin's org-wide view (`org_view.org_wide_view`), a speaker erasure's included;
`namespace.list`, `admin.users` and the unread sources an erasure's status names
(`context.listing_hidden_from`); `namespace.list_mine`, a member's own grant or request
included; the caller API's `/v1/me/sharing-summary`, which reads nothing of such a
namespace; and `namespace.browse`, before its page's `LIMIT`. Each one the gate would
refuse at the label step alone is noted as withheld with reason `labelled_namespace`.
`namespace.join`, which the gate does not check, answers such a namespace in the words of
one that does not exist, to a member too, as `namespace.list_mine` does not list it.
Where only a check whose grant could not be read stands in the way
(`namespace_labels.admits` answers None), the join and an org admin's erasure that names
the namespace answer the gate's retryable 403 instead, never the answer for a missing
name. Each of these reads the org's label state and is refused 503 when it cannot be
read, never answered as if no namespace had a label. Where `namespace_labels.admits`
admits a labelled namespace, the stored answer of the join or of an org admin's erasure
records the caller's read, at viewer, of each namespace the label names; an erasure of a
namespace that is not a collection records the namespace itself instead where it is
restricted or its label names a labelled namespace. A repeat of its key by a caller who
stopped reading a recorded namespace has the call run ([security](security.md)). A label
set that names a labelled namespace is held only with that namespace's label
(`_admission`). With auth off every namespace is read, so the step admits each one and
reads no label state.

A fork is stored as a plain row of its destination and carries no label, and a moved
document keeps its own label, which never names the namespace it leaves. So nothing is
forked or moved out of a namespace with a default label into another one
(`namespace_labels.refuse_labelled_source`): `procedure.fork`, `skill.fork` and
`knowledge.move` refuse such a source with 422 `VALIDATION_FAILED`, reason
`source_labelled`. A copy computes its own label, which carries the source's default label
([lapsed removals](#lapsed-removals)): `memory.copy_to`, `memory.cross_promote` and a copy
rule copy out of such a namespace, and a copy rule from or into one stands only while its
owner holds viewer on each namespace the label names, as the gate's label step asks of any
caller at any role ([copy rules](copy-rules.md#the-owners-standing)). One that stays in
the namespace stays behind its label and is made. With auth off nothing is refused.

`authz.claims_reach` does not take the label step. The step asks it of the request's caller
for each namespace a label names; `namespace_labels._gate_reads` asks it of a lapsed
removal entry's namespace and then applies the label step itself; a copy rule's standing
asks it of its owner's kept claims for the source, the destination and each namespace the
default label of either names, and a run with nobody present reads its source through
`_gate_reads` of those claims (`namespace_labels.principal_scope`) ([copy
rules](copy-rules.md#the-owners-standing)). An org admin's erasure takes the label step:
its org-wide view admits a namespace only where `namespace_labels.admits` does
(`handlers._refuse_hidden_namespace`), and a speaker erasure's own check refuses one whose
default label the admin does not hold ([security](security.md)).

A namespace taken out of the label leaves the removal entries its rows carry in place.
They lapse at read (`label_scope.lapsed`), so a reader who does not read the removed
namespace now is no longer served those rows ([reading labelled
rows](#reading-labelled-rows)).

## Working for

`working_for` names the registered bots a working namespace works for: such a namespace is
read, for those bots, as the namespaces its default label names ([writer
rules](#writer-rules)), so it needs a label. An org admin sets it with the same dry run
and hash as the label.

### A bot's runs for people

In a run a bot makes for a person, by the person's delegation token or acting for the
person strictly ([delegation](delegation.md)), the gate admits the bot's working
namespace at the bot's own role, never above writer, whatever the person or the audience
holds there (`working.working_admits`, the first step of
`authz._check_authorized_claims`):

- The namespace is the bot's workspace, not the person's: a person reads it through the
  bot without a grant there, and a bot writes there what it works on for many people. The
  person's grants and the audience's decide everything else the run reads.
- The label step still runs after it, so the namespace's default label must be read by the
  person within the consent and the bot's roles, and by the audience, or the namespace
  answers as missing (or is withheld for the label, when only the audience lacks it): a
  delegation token reaches a label namespace only when the person approved it. Its
  labelled rows need every namespace their label names, read by the person and the
  audience ([reading labelled rows](#reading-labelled-rows)).
- Writer is the cap: a run that administered the namespace could change its default label
  and lift the label step.
- A restricted namespace, a repository, a shadow and a personal collection are never
  working namespaces, since their gates need a grant or a join the bot's role does not
  stand in for. On a collection the bot's own live grant there caps its role.
- A person's own token, another bot, a trusted caller acting for a person by attribution,
  and a check by `authz.claims_reach` (a copy rule owner's kept claims, the label step's
  read of each namespace a label names, a lapsed removal entry's namespace in
  `namespace_labels._gate_reads`) never take the rule: a person's own read of a working
  namespace they hold no grant on answers as missing.

The same runs list the namespace among those they read (`context.resolve_my_namespaces`),
a strict run whose token claims `*` included, through the same gate, so the audience step
never cuts it there and the label step still may; `namespace.browse` reports the rule's
role there as `my_role`. A call of such a run that names no namespace may land there
(`caller_home.default_and_readable`); a namespace of the consent the run may write comes
first. That default, and the namespaces an MCP `loom_search` that names none is addressed
among, are read under the token's own reach (`reach.token_bound`), since the transport
resolves both before the call binds its own. The rule reads `working_for` on each request
from the org's cached settings above, as the rest of the gate does, so a check sends no
statement for them, and it reads whether the namespace is a repository once per request. A
bot taken out of `working_for` loses the rule once a process reads the settings again. A
delegation token carries the bot's role in a claim only the rule reads (`ns_working`,
[delegation](delegation.md#reach)), so the token admits nothing there once the rule stops.

### A bot's own reads for an audience

A bot's own token, or one of its agents', may read for an audience that narrows it, as a
scheduled run that answers a group does. On the bot's working namespace the gate then keeps
the bot's own check, and the audience step leaves the namespace to the label step
(`working.audience_spares`, asked by `authz.audience_cuts`) for a check at most writer:

- The audience reads the namespace's rows where it reads every namespace of its default
  label, and a labelled row where it also reads every namespace of the row's label. When
  it does not read the default label, the namespace is withheld for its label
  (`withheld.labelled_namespace`), as in a run for a person.
- The bot's own check decides its role there, live grants and its token's claim included,
  so what the token cannot read without an audience stays refused under one: an audience
  still only narrows. A role taken from the token alone, as a delegated run takes
  `ns_working`, would not hold this: a flat token carries one role for every namespace, so
  that role alone would admit the namespace under an audience where the same token,
  without one, reads it as missing.
- The collections the request reads keep a working collection the same way
  (`sharing.readable`), and the label step notes it withheld for its label as the gate
  does.
- Another bot's token, a person's own token and a check above writer stay with the
  audience step, which withholds the namespace from them as from any reader.

Nothing is stored for the rule. A build before it withholds the namespace from such a read
as an audience cut, which is narrower ([rolling upgrades](rolling-upgrades.md), rule
1037).

## Declassify role

`declassify_role` names who may declassify the namespace's labelled rows: `admin`, its
admins (the default), or, on a collection only, `group:<id>`, a group granted on it.
With `declassify_review` on, the labelled rows written there are listed for review by
them. A namespace admin sets these two and `label_person_writes` ([person
entries](#person-entries)) without a dry run. The governance journal reads a group as
widening and `admin` as restrictive.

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
admits it to the removed namespace now at the incarnation the entry names, decided as
`authz.row_reach` decides it without the working rule (`namespace_labels._gate_reads`) and
with nothing noted as withheld, since the read does not leave that namespace out. For each
target with lapsed entries the caller does not hold, the condition adds
`NOT hasAny(reach_removed, [...])`; with none, it is the plain filter (`namespace = ...`
for one namespace, `namespace IN [...]` for several, every name but the reserved ones for
an org-wide read), so a read in an org with no removal entry tests no label column, except
a count kept for every reader (below), and a read that selects the label columns only to
test them selects none (`LabelScope.reads_labels`). A read of whole rows selects them
as it selects every other column: a namespace snapshot selects them so that
`snapshot_fields` refuses a row that carries one, which its payload cannot hold; the
report queue reads every column of a report but its search reference; and a keyed read
selects the row it then judges with `admits`. One read selects a label column to decide
what it derives: the rows a hypothesis's status is derived from (`reads.kind_heads`,
`kind_heads_for_write`) carry their `reach_removed` and `label_set_id`, since whether an
experiment counts for a row compares the name, set and entries both carry
(`record_kinds.assesses`), so the status is the same whoever reads it.

`namespace_labels.request_scope`, the loader boot installs, computes this once per request
and set of namespaces from one cached read per org of `label_removals` (the grant cache
kind `label_removals`). Where entries of those namespaces lapsed, it reads their label
state and the grants to everyone once for every target together, and asks the gate once
per removed namespace. A read that fails, or one that finds more than `label_removals_max`
entries, fails closed: the condition becomes `empty(reach_removed)`, hiding every row that
carries any entry. It then leaves rows of every namespace out, and with no entry to count a
document search still reads each graph, asking for its usual candidates, with the condition
on the keyed read: a page it leaves short is read once more at the candidate ceiling, then
ranked by the namespace's scan and named `permission` (`filtered` under a request filter),
and a namespace read through its clusters is scanned, named `filtered`, until the entries
can be read again. A failed read is logged once until a read succeeds, and tried again a
watermark poll interval later rather than on every request. A request with no caller (a
worker, auth off) has no reader to hide a row from and reads the plain filter; so does a
process with no loader, such as the CLI, but for the import below. These writes that run
in no request read in the scope of no principal whoever asked for them, in the workers
process and the CLI too (`label_scope.judged_as`, `namespace_labels.unattended_loader`):
only the rows every reader of the namespace reads.

- The replay of a queued `memory.set_from_messages` and the observe worker's distillation
  of a session, its facts, transition events, hint and procedure ([deferred and ambient
  extraction](memory-architecture.md#deferred-and-ambient-extraction)).
- The curator's dry run of a drafted answer ([the draft step](curator.md#the-draft-step)).
- `reflection_distill`'s contrast reflection
  ([reflections](../features/memory/procedures-and-learnings.md#reflections)).
- An instance transfer's `memory.bulk_set` calls into a namespace the target serves, from
  the transfer worker or `loom instance import` ([the map](../operations/consolidation.md#the-map)).

So no row that carries a removal entry whose rule lapsed is their peer or keeper: it
neither takes one of these writes in nor refuses it as a close pinned peer. Their pin
guards still read a pinned row that holds the write's key under another agent, user or
session whatever it carries, and hide from them one that scope leaves out, as from a
request that cannot read it (`label_scope.judging`): such a row refuses the write whether
it states the row's text or another, and the refusal names no row.

The weekly stewardship reminder reads its counts in the same scope, though it writes no
memory: the readers of the inbox it posts to are not known, so it counts only the rows
every reader of the namespace reads, and a turn whose removal entries could not be read
posts and cancels nothing ([reminders](stewardship.md#reminders)).

Two figures a process computes once per namespace, with no caller, and shows to every
reader of the namespace count in the same scope, since their readers are not known either:
the health summary `context.pack` renders (`namespace_health._compute`, stored in
`loom.stored_advice` under `namespace_health/2` for every process) and the live-row count
a history policy's `breadth_within` fraction divides by and names as `namespace_rows`
(`history_policy._count_rows`). Neither counts a row that carries a removal entry whose
rule lapsed, nor a row of the derived shadow, and while the removals cannot be read,
neither counts a row that carries an entry. A summary counted while a read of the removals
failed serves the process that counted it and is not stored for the others; one counted
past the bound on removals, which hides the same rows each time, is stored. A reader who
is served more rows than every reader is shown a summary of fewer rows. The summary's call
counts come from the ledger, whose rows every reader of the namespace reads, and the row
of a call that touched a labelled row keeps no key ([the request ledger of labelled
rows](#the-request-ledger-of-labelled-rows)).

The writes below run in no request too, but rewrite a row they read, held to its hash, so
they take that scope for their peers alone (`label_scope.peers_judged_as`): the conflict
check's candidates (the rows a write may merge into, be stored as a duplicate of, be
refused by, flag in conflict or refine), the other rows of its key, a pinned row that
holds its key under another agent, user or session, the rows a restored row was a
duplicate of or in conflict with, and the frozen decisions under other keys that the
extractor reads a candidate as a restatement of (`label_scope.judging_peers`). Every
other read, of the write's own row among them, takes the plain filter, as a read with no
caller does, so a row of their own that carries a lapsed entry is still found and
rewritten, where the whole scope would answer it as missing and refuse or skip the
write.

- The decision extractor: the `decision_mining` and `code_pr_decisions` workers,
  `loom decisions extract` and `loom decisions extract-pr`
  ([mined decisions](#mined-decisions)).
- The decision cascade and the re-derivation worker
  ([the cascade](decision-lineage.md#the-cascade),
  [re-derivation](decision-lineage.md#re-derivation)).
- The split of a narrowed source's decisions the retirement worker runs
  ([narrowing a source](decision-lineage.md#narrowing-a-source)).
- The code link worker's revision of a memory's text to a rename its links followed.
- The close that submits a correction the curator prepared, which revises the reported
  fact ([prepared corrections](curator.md#prepared-corrections)).

So no row whose removal lapsed is their peer either: it takes none of their writes in,
refuses none as a close pinned peer, is flagged in conflict with none, and keeps no
candidate of the extractor unwritten as one it restates. Their pin guards hide a pinned
row under another agent, user or session that scope leaves out, as the pin guards of the
writes above do (`conflict_candidates.pinned_key_holders`): such a row refuses the write
whether it states the row's text or another, and the refusal names no row. The write's
own pinned row is read as outside. In the scope of no principal, a read whose scope was
never loaded is refused, as under an installed loader (`label_scope.scoped`). A serving
replica reports not ready until the loader is installed. A document write or delete
under a scope that failed closed, which would decide over a hidden row its caller may
read as over one it is not served, is refused instead, on the scope alone
(`writes.write_scope`).

The condition applies after version resolution: in the `WHERE` of a `FINAL` read, beside the
fact leg's head test (`fact_sql.head_test_sql`), at the outer level of an `argMax` read, or
on the rows a keyed read returns. `chunks` is append-only and filtered on its liveness
predicate, so its condition goes in the `WHERE`. `chunk_terms` and `chunk_vectors` hold no
label columns. When the condition leaves rows of the request's namespaces out, the postings
ranking takes it through a key set of `chunks` before it ranks. A namespace whose graph may
serve the request counts the rows of `chunks` the removals it does not hold leave
(`vector_index_read.plan`), and weighs them as a filter ([a search through the
index](clickhouse.md#a-search-through-the-index)): under
`vector_filter_postfilter_min_share` of the rows the graph counted, or when the count
fails, the namespace is ranked by its scan and named `permission`; otherwise its graph is
read with the condition on the keyed read, a short page is read once more at the candidate
ceiling, and a page still short falls back to the scan as `permission`. `permission`
tells the reader that rows of a namespace it reads are hidden from it, and so that they
are a large share of the namespace or of the rows nearest its query; it never says which
rows or how many. A graph read the removals alone widen asks for as many candidates as a
filtered one, but `applied` never names its cut at the ceiling, where it names a filtered
read's: a cut that appears only when a row is hidden would tell a reader of one namespace
that at least one of its rows is hidden from it, which is finer than `permission`. The
server's debug log keeps the cut. A namespace read through its clusters is scanned
whenever the condition leaves its rows out, since the probed clusters are the query's
nearest whatever the reader may see in them, and is named `filtered`, the reason a
withheld copy takes. The status of an index plans without the reader's removals
and names neither. Every other candidate is re-read on `chunks` under the condition, and so
is each chunk a page of a search parked: one hidden since the first call counts as
`changed_since_page`. A labelled document's parked chunk names the shadow that stores it,
which the gate refuses every caller and which has no consent of its own (it resolves to the
operator default): the page asks the reach of its target (`parked_reads._target`) and
narrows its capture to the target's consent (`loom_search/parked._namespaces`), and reads
the chunk under the target's scope, so a reader who holds its set is served it, and one who
lost the set since is answered as for a chunk gone since, with the same reads. A keyed read
of a document head applies `admits` to the row it returns, and a read of heads without text
(`documents.revision_heads`, `admitted_heads`, `document_reads.document_heads`) leaves out
a head the condition hides, so a hidden document answers as missing, at every time, and
none of its drafts is served or counted. A count or list of open drafts judges each draft
against every head, and leaves out the drafts at an address whose newest row the condition
hides, and those whose own label it hides ([a draft's own label](#a-drafts-own-label)). An
org-wide read never serves a shadow row; a member reads a labelled row by naming its
namespace. A result kept for later requests, such as a repository's document listing, is
kept and served only while the request reads the plain filter (`LabelScope.plain`), so one
reader's rows never serve another. A count kept once per namespace for all its readers,
such as the document sets of a catalogue card, counts only rows that carry no entry, with
`empty(reach_removed)` in every org, one with no removal entry too: an entry can lapse
while the count is kept, and the count would then hold a row that a reader who does not
hold the entry is not served. The memory views of the
[SQL surface](../reference/sql-surface.md#what-the-views-never-show) follow the same rule,
since a SQL user carries no label scope: `sql_v1_memories` and `sql_v1_memory_history` list
no row that carries an entry, and the history lists no version of a key whose newest
version carries one. A write that rewrites rows it already holds, or that refuses or scrubs
by rows a plain read found, reads every row, so each rewrite carries the row's label
columns and no refusal is skipped; so do a write's draft limits and its check that a row
every reader of the namespace reads cites no one user's document.

Stewardship names no target whose head the condition hides, a memory's or a document's,
while it lives and after it is deleted, as long as a row of it is left, since a tombstone
carries the label of the row it replaced: its list leaves the item out of its items and
counts, its other ops answer as for a key with no item, and the audit row of an assign or
a review by a reader of the label carries it ([audit rows](#audit-rows-of-labelled-rows),
[stewardship](stewardship.md#how-a-state-is-derived)). It judges a document, as a memory,
by its rows under the namespace and its shadow, live ones first (`documents.label_split`),
so a document a labelled write stored in the shadow stays hidden though its tombstone under
the namespace carries no label. The heads without text above judge a head under the name
they read and serve a live head only when its own row is admitted. The reads of an
address's drafts and past versions judge it the same way, since what they serve are its
rows under the namespace: `drafts.get_reads` and `drafts._lives` (a document's drafts),
`past_time` (a point read with a time field) and `code_drafts`.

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
(`held_decision_record_history`). Unlike the reads above, a decision record's history
selects its newest record's label columns under every scope, one with nothing to leave out
included: the run's record takes them of a record a reader is served
(`decision_targets.reader_view`). A read at another time (`as_of` or `known_as_of`, as
`memory.get`, `memory.get_by_id` and `memory.list` take them) reads the version history
(`server.memory.store.past_time`) under the condition too, as the list below describes.

A Postgres head read puts `where_pg` beside its other terms, the search reads of the heads
(`parent_heads`, `duplicate_status`, `usage_rows`) included. The two that judge a hit tell
a head it leaves out from one that shows no document ([waiting for
publication](#waiting-for-publication)): `live_versions` selects the condition beside the
head instead, and `chunk_heads` keeps it on the heads it opens and probes each writer once
for a head it leaves out. A read that loads heads by id or by key and filters them in
Python (`heads_by_ids`, the conflict check's peer heads) applies `admits` to each head.
`heads_by_ids` reads each id under the names `key_sql` renders for the scope, the
namespace and each shadow the scope reads, and serves a head under the name it is stored
in; `heads_by_ids_for_write` reads the namespace alone. So a plan of `instructions` names
a memory given by its full id that only a shadow the request reads holds, and an upstream
note names a successor stored there. On ClickHouse the statement that finds each id's keys
takes the whole condition (`namespaces_sql`) beside those names, as a filter before the
heads read judges each head, so an id held only under a set the scope does not read costs
the statements an absent id costs. With `shared`, either read leaves out a person's kept
version before it picks the id's newest head: the review queue serves a decision so, and
`decision.review` reads and acts on that head (`live_head_by_id` with `shared`, which
reads the shared head alone and notes no kept version), so a review lands on the row the
queue lists, and a status or attestation it writes never lands on a kept version. Its
served reads take the label scope of the namespace the decision is stored for
(`naming.target_of`), whichever name holds the row, as its grants, its edges, its
proposals and its decision record do; its review records and status writes go where the
row is stored. A correction or an accepted revision rewrites the decision beside its
record, which the namespace alone keeps, so `decision.review` refuses either of a decision
stored in a shadow, a correction's dry run included, 422 `label_too_wide` with `cause:
record`, naming no namespace, as `memory.update_by_id` and `memory.restore` refuse a
revision of one (`labels.refuse_kind_row_in_shadow`), with nothing written. A caller the
row's label leaves out is answered as for an id nobody holds, before the refusal is
judged. The review queue and the trust fields offer neither on such a decision, open or
refused (`RowFacts.stored_apart`), and read the caller's grants on the namespace. Neither
names `owner_inactive` for it, since `decision.review` corrects no decision stored there:
the queue lists that kind, and the worklist's owner count counts it, from the namespace's
own rows alone (`decision_owners.open_owned_sql`). The trust fields read a decision's
edges, active record, re-derivations and proposals under the namespace's key, whichever
name holds its row, as `decision.review` and the queue do. `memory.get`, which serves a
person their kept version of a decision when it is newer than the shared one, offers and
refuses no review action on it, and names no kind or pending revision on it. It serves the
kept version the people fields of the key's active record, which the caller's label scope
reads under the namespace's key as it does for the shared version, and the `use_guidance`
reason `people_unconfirmed` they give (`DiscussionFacts.people_unconfirmed`), only while
the request is served the shared version of its id beside it, so the kept row shows nothing
of the record the shared one does not (`decision_trust._shared_served`). That record is the
writer's at the key, whichever id holds it, so a kept version beside a shared row of
another id, or one the request is not served, takes none of it. A caller that acts on the
namespace's own rows reads them alone with `own_heads_by_ids`, under the scope's targets
(`without_shadows`), so no shadow row is read or noted: the conflict mark, which flags no
shadow row, a decision report, which reads none of the shadow's heads, the link
suggestions and the kinds an accept writes on the namespace's own rows, and the team
memory `memory.move_to_team` retires a note behind as one that holds its text. A change
request reads a memory's shared heads under both names with no label check
(`settling_heads_by_ids`), whoever may read them: it is settled by the memory's one shared
head, and stays open while each name holds one, and it is filed, shown and decided on the
newest shared head its caller reads, which the request notes. A person's kept version,
which keeps the memory's id beside the shared one
([kept versions](#kept-versions-and-sharing)), is left out of each.
The rows at a kind's keys (`reads.kind_heads`) read the heads of the namespace and of each
shadow the request reads under the Postgres authority too, under the condition their
ClickHouse statement takes, rendered on `loom.memory` with no version a publication
request lets in (`pg_memory.readable_key_heads`), so a key's kept version and its shared
one are two of them under either authority.
`live_heads` judges the heads of the namespaces it is given under their scope: in the
`WHERE` of the Postgres heads, and with `admits` after ClickHouse resolves each key's head
in the namespaces `key_sql` names. Read for every namespace, as an id's holders are, it
leaves out every shadow's head, since an org-wide read serves no shadow row. It reads the
other heads' label columns and judges each by its own namespace's scope only while the
request's org-wide scope leaves rows out; otherwise that one scope keeps them all, so a
caller with nothing to leave out in its org sends no label column and loads no other
scope. `id_liveness.live_or_merged` matches each head `live_heads` returns to the id asked
under the head's target (`naming.target_of`), so an id whose head the derived shadow holds
reads live while the scope admits that head. It reads under the request's scope less the
versions a publication request lets in (`label_scope.without_requested`), and a skill's
evidence state (`evidence_states.memory_states`) reads the head it resolves under the same
scope (`reads.heads_by_ids`), so a labelled memory the scope reads answers its own state
and one it leaves out reads `gone`, with the statements of a memory no row holds. A shadow
head's contradiction is read from the corrections of its target, where a session records
them, and its marks are answered for the pair asked.

The conflict check, the dedupe reads and the pinned-peer statement take the condition too,
so a write is judged only against the rows its caller may read, and a hidden row reads as
absent to the request; a dedupe read of the rows a search pooled, or of the ids they name,
scopes each namespace by its target and renders the condition on `loom.memory`, so it
judges the caller's own rows of a set read on those rows alone as the legs ranked
them. A `memory.bulk_set` entry folds into a keeper of its bytes only when the
caller may read the keeper's newest version and it carries no lapsed removal entry,
as a row the entry is judged beside (`bulk_set._bulk_identity_dupes` under
`label_scope.beside_write`, and `admits` on the Postgres keepers' heads), and only
into a row of the batch's own namespace, where the entry is reinforced. A write by
key that first lists the key's live rows (`memory.update`, `memory.amend`,
`memory.apply_everywhere`) lists them under the condition, as its read by id does,
so a hidden row makes no key ambiguous. `conflicts.list`, `memory.proposals` and
`memory.history` name no conflicting peer the caller may not read, not even by its id,
under any read scope (`conflicts.ids_in_scope`, each key that holds the id judged alone),
and `conflicts.list` says that one was left out (`conflict_with_hidden`);
`memory.dedup_list` names no canonical the caller may not read.
`memory.dedup_resolve` settles a pair that list names, a pair stored in the shadow
included. It finds both ids under the target and its shadow in one statement under the
condition less the requested versions, reads in full only the heads that condition
admits (`reads.served_heads_by_ids`), and writes each row under the name it is stored in,
judging the head it lands over by the condition again. A row the caller may not read, or
one rewritten since under a label set it does not read, answers as a missing one: nothing
of it is cleared or tombstoned, and the call's statements, answer and audit labels are
those of a pair without it. The exception is an id held under two keys of one name (a
namespace restored into itself under another agent): it is read and written at that
name's newest head of it, so a newer head the caller may not read answers as missing,
though the other key's head is one it reads. With the label sets unread the scope serves
no shadow row, so a pair stored there answers as missing. A kind's row tombstoned by id
there, by this op or a blacklist sweep, retires its key's records under the target, as a
delete does.
A superseded hit names its successor's key while the condition admits the successor's
live row, and its id while it admits the successor's deleted row
(`dedup.superseded_successors`); otherwise it names none, as for a successor no row holds.
Of a successor id held under two keys, the live row is read before a deleted one.
`memory.get`, `memory.bulk_get` and `memory.statuses` name a superseded row's successor by
id under the same rule (`served_superseded.shown_successors`, `dedup.read_ids_in_scope`),
on every read, narrowed or not.

Labels decide who reads a row, so `memory.dedup_collapse` judges each duplicate by the
stored row the caller reads. It takes the duplicates the caller may read, those of the
derived shadow included, each stored row a pair of its own. A kept version in the shadow
shares the identity of the target's row, so only the name that stores each tells their
documents apart: the pass reads and restamps each duplicate's search documents under the
name that stores it. A key keeps a document per embedding model and a rewrite replaces
only its own model's, so another model's document can be of an earlier version under a
label set the caller does not read: the pass restamps only the documents that carry the
label set and removals of the row it read. A relabel in place whose vector re-emit failed
(`labels.relabel_in_place`) leaves the row's documents under the old label, so the pass
leaves them active too; `loom reconcile-status --org <org> --namespace <name> --apply`,
run on the name that stores the row, mirrors the row's status onto them. The mirror reads
take every live document at the keys, those under a set the caller does not read included,
so they run as private work (`diagnostics.private_work`, with `ch.op_named`). The request
counts none of their statements, rows, bytes or ClickHouse time, in `Server-Timing` or in
its ledger row. They carry no request id or call tag, so `cost.summary` joins none of their
compute to that row. Their `log_comment` names the op alone, so they still group under it in
`system.query_log`. A pass answers and counts the same whether or not such a document lies
at a key.

A write that goes above a key's head, or whose refusals guard live data, reads the head
with `get_by_key_for_write`, which leaves no row out. `memory.bulk_set` lands above a head
its caller cannot read under either authority: the new version keeps the head's memory_id
and label columns. Such a head restates no value in a batch entry, so its lock refuses
every value, the head's own included, and its pin every entry that does not pin. A refusal
over it names none of its lock's reason, locker or expiry, nor its author or kind. Its
pin's refusal, and the 423 of a lock that lets a value through, name the head's id, which
the write that lands above the head answers too; a lock that refuses every value lets no
write land, so its 423 names no id. `memory.set` reads the key's versions under both names
and is guarded by the version its caller is served alone
([one current version per key](#one-current-version-per-key)): a version it is not served
meets no lock, pin or `if_match_sha256`, and the write lands above it as a new row.

The read of the pinned row that holds a write's key under any agent or session
(`conflict_candidates.pinned_key_holders`) takes the rows the write is judged beside
(`label_scope.beside_write`), by the label set its row is stored with: the target's rows,
and for a labelled row those of its own set in the shadow where the request reads that
set, whatever rows of it the request's per-item mode serves. A row of another set, or one
a publication request lets in, holds no key against it, and an unlabelled row reads no
shadow row. `memory.set`, a `memory.bulk_set` entry written alone, an update, a restore,
`memory.copy_to` and `memory.cross_promote` all read it so; the batch path of
`memory.bulk_set` stores no labelled row and reads the target's alone. The read keeps one
pinned row of the key and scope for each name it reads, ranked, and the write is judged
beside each, so a restatement of the target's pinned text does not let it stand beside
another text pinned in its own set. Where rows of both names refuse it, the refusal, a 409
or an agent's 423, names the first one the caller reads, and names none only when every
refusing row is hidden from it. Within one name only the top-ranked row is read, so a
newer row of that name the caller may not read stands in front of an older one it may. A
write that says again the text its served version, or the row it revises, holds in that
scope passes beside each, as beside the pin of a single name, where the label it stores
holds that version's entries and items, so that every reader of the row it stores already
reads that version. Where it drops one, the text is new to those readers, and each pin
judges it as a new text, an agent's restated pin too (`pin_guard.reaches_past`, in
`memory.set` and in `pin_guard.refuse_beside_pin`): a labelled revision or a share of the
writer's kept version drops the kept entry, and a disclosure, through `memory.set` or of a
labelled row by id, drops the items. A declassification (`governance.declassify`) is not
judged beside pinned rows: a person who holds the declassify role rewrites the rows it
selects in bulk, confirmed by the hash of a preview, and never selects a row whose label
carries items. `memory.set` reads the pinned rows beside the key's versions for its own
label, and again once the label it stores adds the served version's, or keeps that label for
a write that computed none. The read leaves none of those rows out: one the caller may not
read refuses the write, its own text included, and its refusal names no id, since no write
lands above that row. A pinned row of the write's own set that the caller's scope admits is
named, as a target's pinned row the caller reads is; one its per-item mode leaves out
(`include_per_item` false or `own`, or a client that sends none and reads its own rows of
the documents it is served) refuses unnamed. Where the request's scope may leave out a set
the caller reads, the guard judges that set itself (`conflict_candidates._reads_unseen`). A
set of no items in a capped shadow, whose sets the loader did not load whole, is read when
the caller holds every entry it names. A set that carries items is never read where the
loader checked every item of it and refused it (`LabelScope.items_judged`, kept per set, so
a bound or an unverified check of another set changes nothing). Where no check of the scope
judged it (`include_per_item` false on `memory.set`, a `none` ceiling,
`label_scope.per_item_ceiling`, or a check of item sets that stopped at a bound or could
not be verified, `items_past_bound`, `items_unchecked`), a label the write computed is
read when the request's own settlement of its items found every item's list admitting the
caller (`Resolved.names_items`) and the caller holds every entry it names; a share's label
is read so by the share's own settlement of the items its row carries
(`share.Share.items_read`), and a caller's revision's label, the writer's joined with the
head's, by the writer's settlement of its reads (`update._revision_label`). A restore, and
an update that keeps its row's label, store a label whose items no check of the request
answers: where the check of item sets could not be verified (`items_unchecked`), such a
write is refused, as for unread label sets below, with no statement added; after a bound
or under a `none` ceiling it reads no pin of that set, so a caller whose access to an item
was revoked learns nothing of the set's pins, and such a pin does not hold the key against
the write. A copy computes its label (`labels.label_for_copy`) and carries no items. The
caller holds an entry as the loader judged what the request holds (`LabelScope.held`, a
person by whom the request reads as), on either backend, and an entry
the loader did not find held as the gate judges it now (`namespace_labels.entries_held`,
through `pin_guard.entries_held`), at its current incarnation, and where the gate cannot
answer, or its check fails, the write is refused as for unread label sets below: the loader
judges only the namespaces its loaded sets name, so a set past a capped shadow's cut may
name one it never judged. What the writer's runs read once does not count, since a grant
revoked since leaves the caller without it. Such a row refuses unnamed, but in a capped
shadow under ClickHouse, where a read's term admits it, it is named. A caller's write never
reads a set that names a namespace or a person the caller does not hold, nor one whose items
the loader refused, on either backend, so nothing a write's label declares tells the caller
of another identity's pins. Where the shadow's label sets could not be read whole
(`shadows_unread`) and the request's scope does not read the write's own set, neither is
known: a labelled write is refused 503 `label_state_unavailable` (`retry_after_s` 5) before
any pinned row is read, whatever pins its set holds. The guard of a labelled write takes the
request's label scope of the target before its read and notes nothing that scope lets in as
served (`request_work.uncollected`), so the run's record of the reply takes nothing from it;
beside a pinned row it takes the scope as a read does, and the guard of an unlabelled
write takes it only then. A write with no caller, such as a pipeline's revision, has no
reader to hide a row from: it reads the rows of its own set and names them. A `memory.set`
whose row is stored in the shadow, by its own label or by the one it keeps from the
version it replaces, offers no change request for its text (`pin_guard.held_change`).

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
only those its caller may read. A keep decides the retirement of the rows it replaces
that its caller may read; one its caller may not read was never shown, so it is retired
only when its standing does not outrank the kept row, and otherwise stays live and is
flagged for review.

A hypothesis's status is the namespace's, so its recompute reads every row at its keys and
at its experiments' keys (`kind_heads_for_write`), and the status a write sets does not
depend on what its caller may read. An experiment counts for a hypothesis row only when it
is stored in the row's target or under the row's own name and label set, and carries no
removal entry the row does not (`record_kinds.assesses`), so every reader of the row can
read the experiment its status names, and the write answers only the status of rows its
caller may read. The recompute reads the target alone, and `memory.chain` counts the same
experiments for a row of the target: one under the derived shadow counts for none.

The owner's proposal rules decide for the namespace too: `proposals.apply_policy` reads the
pending rows of the graded keys and their groups with no label condition, so what a grader
may read changes no rejection or publication. `run.grade` takes any writer, so the rules
run apart from the grading request (`run._policy_apart`), and nothing of their work tells
the grader of a row it is not served:

- The grader's label scope of the namespace, which narrows the answer, is read once before
  the rules, for every grade whose runs used a memory, as the request's own work, and the
  request's memo of it answers the rules' own read (`whole_rows` names the namespace by
  it). The rules run as private work: their statements count in no part of
  `Server-Timing` or of the request's ledger row, so a grade reads the same whether or not
  a hidden proposal waits at the key.
- The rows they decide are noted for no audit or ledger row of the request
  (`audit_label.unnoted`). Each decision's own audit row carries its row's label
  (`audit_label.subject_field`), so a reader the label hides is not served it.
- Their `degraded` notes, such as a policy that could not be read or peers an accept could
  not flag, and a failure that stops them, are logged once the private work ends and kept
  off the answer. The next grade applies the rules again.

`proposals_decided` names only the decisions whose row the grader's scope admits (`admits`
on each decided row), with no key or count of the others, and notes each labelled row it
names, as a read that serves the row notes it. A scope that cannot be read names no
decision, and one that rests on a grant check that could not be verified leaves out the
rows it hides; either marks the request unverified whether or not the rules decided
anything, as does a check the rules could not verify, even when they then fail.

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
memory the condition hides is left out with the parent. The parent is the row of the
chunk's identity in the namespace the chunk is stored in, where a labelled row's chunks
are stored with it: a row of the same identity under the other name, such as a person's
kept version beside the shared one, decides nothing about the chunks of the row a reader
is served. An imported chunk (`memory.import_evidence`) is stored in the namespace it was
imported into, or in its derived shadow when its label is stored apart ([evidence
imports](#evidence-imports)), and judged by its parent there. The query-spelling roll-up
counts every row of a namespace, so a search reads it only while its scope leaves no row
of the namespace out (`LabelScope.narrows`); otherwise it counts the rows it may read.

A `memory.search` or `memory.search_trace` that reads the whole namespace is refused 422
`SCOPE_TOO_LARGE` past `LOOM_SEARCH_SCOPE_CEILING_ROWS` on a count of every vector row of
the namespace, those a removal hides from the caller included. The refusal is a cost bound
and stays. Its `vector_rows`, that count, goes only to a caller whose scope leaves no row of
the namespace itself out (`LabelScope.leaves_out`), decided by the scope alone, before
anything reads the rows (`scan_ceiling.refuse_search`). A caller who is served fewer rows
gets the same message and `ceiling` whatever the count holds, and so does a caller whose
scope cannot be loaded (`BACKEND_UNAVAILABLE`): the refusal stays the 422 no resend changes,
not a 503. The count is kept in the process and refreshed under no caller's context, so the
refusal sends no statement of it. It loads the caller's scope, as the search it stops would:
the load's statements count in the refusal's ledger row and `Server-Timing`, a gate check it
cannot verify writes that row with status class `server`, and a platform grant that admits
one of its checks leaves a `namespace.platform_access` row. The load reads label state and
grants, never the namespace's rows. The rows of the namespace's derived shadow are not in
the count, so a caller who reads only some of its label sets is still told it. A taken-up
namespace past the same ceiling is left unread and named with no count, and a write's
`namespace_over_scan_ceiling` flag names the ceiling alone, whatever the caller reads of the
namespace.

The change watermark of a `memory.list` answer (`namespace_version`) is the later of the
newest version among the namespace's rows the request reads (`reads.namespace_version`,
which leaves out the rows that carry a removal entry the request does not hold,
`removals_and`, and tests no label column when none is left out) and the newest among the
rows of its shadow the request's scope reads (`reads.readable_shadow_version`); a
`kept_only` list's is the newest among the rows of the person's kept sets alone. Both
statements also keep to the request's read scope (`scope_where`), as the list's rows do: a
request whose read scope is narrowed to a user or a session takes no other user's or
session's version. A write stored in the shadow alone moves the watermark for the readers
of that write and for no one else, and a write to a row of the namespace that the
request's removals or read scope hide moves it for no reader the row is hidden from. So a
`known_version` poll lists the write for a caller who may read it and answers `unchanged`
to one who may not, and the check after a list's rows serves the version a list would name
without such a write. The statements take no `FINAL`: they serve no row, and each version
is tested on its own columns. The list's remembered counts key on the two versions the
watermark is the later of, since it names the later one alone, and on no version of a row
the caller is not served, so no such write moves their key: whether a list counts again,
and the statements and timings its answer reports, follow no write to a row the caller is
not served, beyond the order in which the bounded cache of counts drops its entries, which
other callers' keys move. A request whose read scope is narrowed to a user or a session
reports no store figure at all ([the request ledger](#the-request-ledger-of-labelled-rows)).

The watermark names a newest version, so a `known_version` poll can be answered `unchanged`
after a change that leaves that version where it was; a list sent without `known_version` is
always whole. A revision that adds an entry the caller does not hold moves that caller's
watermark only when the version of the row the caller read was the watermark, and then only
once ClickHouse has merged that version into the row's newest. Until then the row leaves the
caller's list while the watermark stands: a poll answers `unchanged` and keeps the row, and
a client that pages the list (the dashboard's `listPages`) reads two pages under the same
version while their offsets shift by the row, so it can report the list read to its end
with a row skipped. A write draws its version from its writer's clock before it is stored
(`rows.next_version`), so one can be stored under a version below one the watermark already
names, and leaves the watermark as it was. A grant change, a removal entry that lapses, a
change to an item's list, and a hard delete by an erasure or the retention window write no
version: each can change what a caller lists and leave its watermark where it was. A
`total` or `today` the list remembers can be served after:

- a write stored under a version below the newest its key holds for it (the newest the
  request reads of the namespace for a row of it, the newest the request reads of the
  shadow for a shadow row), or after such a hard delete, for the rest of its UTC day at
  most;
- a revision that adds an entry the caller does not hold to a row it counted: the total
  and, for a row created that UTC day, `today` stay one high for each such row until a
  write the caller reads moves a version, the merge above moves the watermark, the
  caller's label scope changes, or the UTC day ends.

The total a list counts again under a scope serving every per-item row its caller's check
admits ([access lists](access-lists.md)), from which it takes its `left_out`, is remembered
under the request's own two versions: a per-item row the request leaves out is a shadow row
it does not read, so a write to one leaves `left_out` off until a write the request reads,
for the rest of the UTC day at most.

The agent list skips `FINAL` while the condition names the namespaces alone, which every
version of a row matches alike; once it reads a label column (`LabelScope.reads_labels`)
it merges versions first. A cache of a read's answer keys on the scope beside the read's
arguments (`LabelScope.cache_key`): a grant change moves the scope and leaves the rows and
their namespace version as they were, so one reader's `memory.list` counts, query
spellings or code search directories are never served to another. The conflicts review
counts are the exception: they key on the caller's credential and principal set
(`context.principal_of`), not on the label scope (`LabelScope.cache_key`), so a grant
change shows in them after at most `LOOM_MEMORY_CONFLICTS_COUNT_TTL_S`. The mentor's read of
an agent (`mentor._agent_read`) runs bound to no caller, so the scope of its caller, for the
token's audience claim or, without one, the audience its request reads for, is resolved
first and handed to its statements. The read keys on that scope's `cache_key`, every plain
scope as one key, and a scope that cannot be resolved, or rests on removals, label sets or a
grant that could not be read, counts no labelled row rather than reading the plain filter. A
read under a scope that is not plain is stored in `loom.scoped_advice` under the key's hash
(`LabelScope.digest`), the same in every process because `cache_key` holds no set; one past
the org's removals bound (`summary_unread`) is not. A stored `memory.ask` answer (a
precedent) keys on what the ask's search may read of each namespace it reads, that
namespace's scope read alone as the search legs read it: the namespaces it reads beside the
addressed one while every reader of each reads the same rows (`LabelScope.plain`), else
each scope whole. An answer is not stored when a row of its window, or a ranked row its
window leaves out, which the synthesis prompt stands for with one line, is of a namespace
the key does not read or is a labelled row those scopes leave out. Its evidence names a
labelled row by the shadow it is stored in, read again under its target's scope, so it never
shares an identity with the target's row of the same key. That read names `loom.memory`,
as the legs read the row: under per-item `own`, and for a set read on its own rows alone
(`LabelScope.own_only`), it reads the caller's own rows, and it reads no version an open
publication request lets in, which no search serves. A search document carries its memory
row's label set and removals, which the search legs test on the document. Each leg also
reads the namespace its row is in, which the hit keeps off the wire beside the target its
reply names (`search_types.stored_namespace`). Every later read of the row by its key (the
guidance and review heads, the date window, the Postgres authority's check) reads a labelled
row in its shadow, and only for the hits the legs' condition admitted. So do the reads that
rank or explain a hit: the pin, lock or attestation that holds its boost
(`reads.fetch_holds`, the newest version of the row in the namespace it is stored in, never
a row of the same identity under the other name) and its `entity_via`
(`output._fill_entity_via`). `loom.memory_folds` holds one row per memory, keyed by the
memory's identity less its session and by its id, under the name the memory is stored in,
with no session and no label column. So each row takes the folded count of the memory it
holds under its own name, a row of the derived shadow and a kept version, which keeps the
shared row's id, included: in the fact leg's rank (`reinforcement._own_fold`: the holds,
read with the fold, name the memory each row holds), the score order of `memory.list` and
of the stack's recent section (`usage_counters.folded_join`) and the instructions plan's
order of a namespace's rules (`instructions_plan._read_helped`). A hit's
`reinforcement_count` under `include_usage` is its key's: the largest folded count of the
copies of the key the read serves, each copy's own, so two hits of one key in two sessions
show the same count. A copy the reader is not served, in another session or under another
label set, neither lends a row its count nor takes it away, and no later fold of it moves a
served row. A row with no hold takes no folded count and ranks by its write-time base.
Under the Postgres authority the counters a page of `memory.list`'s score order serves come
from `loom.memory_usage_counters`, one row a memory, keyed by its namespace and id
(`pg_memory._counted`), so a row of the shadow shows its own counts there, and the page
keeps the folded score's order. A procedure's key vector comes from the newest row of its
key that holds one and that the whole condition admits within the request's read scope,
named by the target (`procedure._load_key_embeddings`). Under the Postgres authority the
chunk leg reads a chunk's parent head in the namespace the chunk is stored in
(`pg_memory.parent_heads`) and drops the chunk when that head is not served, as
ClickHouse's `NOT IN loom.memory FINAL` keyed by the chunk's namespace does. A hit's usage
counters (`include_usage`) are its own copy's: a ledger credit counts for the row of its id
stored under the name the credit was recorded under, and for no other
(`payload._credit_owners`).
Every writer of a usage credit (`memory.outcome`, `memory.outcome_run`, `run.complete`, a
batch's merge and restatement, a capture's dropped restatement, the recall touch and the
usage fold) records it under the name the credited row is stored in, a labelled row's
under its shadow, so a kept version's credit is told apart from the shared row's of its
id; a batch and a capture name each row by that name and its id together. `memory.set`'s
merge records its evidence under the write's namespace: only a write stored there bumps
the row it merged into, and it is judged beside the namespace's own rows alone
(`label_scope.beside_write`). The reads of a row's usage totals (`memory.get`,
`memory.list`, the stack, the outcome's answer, `memory.proposals`, team promotion, the
namespace worklist, `memory.health` and the owner report) and the quarantine's count take
the same rule, by the row's stored name and id. The quarantine rejects under the name the
row is stored in, and in a shadow only the row the reporter was served, by its id and
label set: the shadow's other copies of its key can carry labels the reporter does not
read, and a relabel between the read and the reject moves the row to a set the reporter
was not served. When the head it finds has moved, or the id is held under another key, the
reject leaves it and answers that nothing was quarantined. A credit recorded under the
target's name for a row of its shadow counts for no row of the shadow. The check that a
report sent again labels nothing twice reads a row's labels under its name, and a kept
version's under its target's name too, where a build that recorded every label under the
namespace's name put them. The curator's harm, use and served-day reads (`curator.harmed`,
`curator.usage_labelled`, `curator.served_days`) count a credit or a served day for the live
row the request reads under the name it was recorded under: the harm and served-day reads
through `curator._read_rows`, and the probe through its own read of `loom.memory` with
`FINAL` (`curator._USAGE_LABELLED_SQL`). `curator.used_since` and `curator.served_days_of`
read a pin's labels and a candidate's days under the name `curator.pinned_rows` or
`curator.unpinned_ids` returned for it, each with no version an open publication request
lets in and with the request's own rows of a set it reads on those alone: the credit or
served day of a row the request's labels hide, such as another person's kept version,
neither lists an id, counts toward the read's bound nor decides whether the namespace labels
usage. A kept version's harm reports count for its own person, who reads it, summed with the
shared row's on the id. A scheduled pass, which reads under the target's plain filter, counts
no credit or served day of the shadow. The harm, served-day and usage-label reads hold the
request's store figures back by their scope, as the reads at ids below do.
The curator's failed-run keys and its read of the read record (`curator.failed_keys`,
`receipt_reads.broad_readers`), once they find as many keys as they ask for, count a key
only where the request's label scope admits a live row under it with a status the section
lists, so no scan cap moves with a key that only a row the caller is not served holds.
The `pin` section then counts the readers of each row it admits under the keys the read
record returned, by the receipts of that row's versions, search documents and texts, each
version and document judged by its own label columns (`receipt_reads.row_readers`), so a
row the caller is not served adds none of its readers to a row under the same key unless
it holds the same text.
They hold the figures back by the same scope before their first statement.
A retraction reads the namespace's labels under both names and cancels each under the name
it was recorded under. A `bodies="source"`
passage, named by the row's shadow, is read under the label scope of the shadow's target
(`payload._source_passages`), which admits only the label sets the request holds there. A
parked page is served to whoever sends its handle, so its next read tests each row against
the label condition of the caller reading it (`guidance._label_denied`): a fact or anchor
row on its head, read in the namespace it is stored in, and a chunk, record or observation
row on the label columns its leg read with it. The head names its writer, so the caller's
own rows of a set read on those rows alone pass as on the first page. A chunk of such a row
reaches a page folded into its row's hit (`pool.fold_set_chunks`), which is tested on that
head, and the record and observation legs, whose condition names no writer, rank no row of
such a set on the first page either. A row of a shadow that neither test can reach is left
out, and the page counts a row the condition leaves out with the rows it withholds, not
with the stale ones. `memory.ask`'s own lookups (identifiers, completions, a mention
window, the bridge read) read the namespace and label columns with each row, and the
observation, interval, record and chunk legs note each row they serve with its label
columns. The model's window can hold a row the answer's `results` leave out, and every
synthesis prompt names the ranked rows the window leaves out by count, dates and key, so
the ask notes each row of its settled window and each ranked row the window leaves out for
the run's record, with the label columns its leg read or, without them, its namespace's
fallback (`read_receipts.note_window`). A parked page runs no leg, so it notes each record
or observation row it serves, and each chunk with no parent memory: the receipt names no
row of either. The hit's read receipt and the run's record name the shadow, so a write made
after the search takes the row's label.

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

A read of memory at keys or ids prunes by the names alone and applies the condition after
the merge, so the rows and bytes it reads grow with a row at its key that the condition
leaves out: a version of another label set in the shadow, or a person's kept version, which
holds the shared row's id. `Server-Timing` and the request's ledger row would tell such a
key from a key with no version. So `reads.get_by_key`, `get_by_id`, `get_many_by_keys`, the
reads built from its locate (`head_versions_by_keys`, `label_heads_by_keys`),
`statuses_by_ids`, `versions_by_ids`, `heads_by_ids` and its read of a namespace's own rows
(`own_heads_by_ids`, which names no shadow, as the plain filter does), and `live_heads` over
named namespaces, which `served_heads_by_ids` finds the pair of `memory.dedup_resolve` by,
hold the request's store figures back by the scope they read under
(`request_work.withhold_store_parts_under`): always when its condition reads a label column
(`LabelScope.reads_labels`), and under any other scope in an org that may hold a labelled
row (`request_work.withhold_store_parts_in`). The plain filter of a target names no shadow,
but a table sorts by namespace name, byte by byte, so once its parts merge, a granule at the
edge of a namespace's rows can hold rows of a derived shadow sorted beside it, its own or
another namespace's (`team` sorts between `tea` and `tea~derived`), and a read at a key
there reads them too, their values' bytes included, whatever key it asks: no condition
prunes inside a granule. In an org that holds no labelled row no shadow holds a row, and
these reads keep their figures. Under either memory authority such a `memory.get`,
`memory.get_by_id`, `memory.bulk_get`, `memory.statuses` or `memory.dedup_resolve` carries
no `ch` or `pg` part in `Server-Timing`, and its ledger row no statement count, rows or
bytes read; an operator reads its statements in `system.query_log` by the request id. The
scope and the org decide before the read, whatever it finds.

The other reads at keys, ids or a block's identity that prune by the names alone and judge
what they read after decide the same way under the request's scope
(`request_work.withhold_store_parts_under`): `reads.kind_heads`, `heads_at_keys`,
`actors_by_key`, `served_heads_holding`, `key_holds_established_fact`, `whole_rows`,
`rows_at_keys`, the heads and holds a served row's guidance is read from (`guidance_heads`,
`row_dates`, `fetch_holds`), the `high` and evidence guards (`high_memory_ids`,
`evidence_marks`), a key's history, each version judged on its own row with no `FINAL`
(`history.list_history`, which `memory.history` reads, `versions_by_hashes` and
`key_versions`), a read of memory at a past time (each statement `past_time.scope_filled` or
`heads_filled` builds, which `versions_at`, `versions_naming`, `version_rows`, `rows_today`
and `bounds_and_heads` take, `ladder`, and `holders_at`, `key_of_id` and the Postgres heads
of `rows_today` and `bounds_and_heads`), the upstream rule's reads
(`upstream_reads.version_states`, `holds_state_rows`, `keys_of_ids` and the change reads,
`changed_upstreams`, which the `upstream_changes` of `memory.get` and `memory.get_by_id`,
search guidance and the worklist reach, and the rule's ladder and Postgres heads,
`upstream_reads._ladder` and `pg_head_versions`), the decision rows, records and run records
that `decision.pr_block` and a knowledge read's decision parts read (`records.key_row_facts`
and `decision_rows_in_scope`, through `records._in_scope`, `active_decision_records`,
`decision_record_versions`, and `records._run_records`, which `run_decision_keys` and
`decision.decisions_for_runs` read, so a block not yet sent reads the same with and without
hidden decisions), a render of working-memory blocks (`working_memory._render_rows`), the
reads `curator.status` and `curator.opinions_request` make at keys, ids and stored revisions
(`curator.rows_by_key`, `rows_by_identity`, `unpinned_ids`, `shown_chars`,
`cited_evidence`, the lookups of `failed_keys`, `served_days` and
`receipt_reads.broad_readers` and `row_readers`, and the chosen proposals and their texts, `chosen_rows` and
`opinion_texts`), the rows a
`memory.outcome_run` credits (`ops._recalled_rows`, the namespace's own rows at the
recalled keys), the decision heads and the other documents a removal or a restore of
documents counts by (`decision_lineage._admitted_heads`,
`document_state.admitted_head_facts`; **Removal counts** under
[mined decisions](#mined-decisions)), the decision rows the cascade's counts and a source's
live decisions judge their edges by, read over the namespace
(`decision_lineage._counted_scope`; **Cascade counts** there), and the reads that follow
the memories search hits name to their links in `loom.memory_belief_sources`, under each
name the links can be stored in: `memory.search`'s evidence support count and source
passages (`evidence_support._evidence_support_count`, `payload._source_passages`) and
`memory.ask`'s deep pass (`deep_evidence.fetch_raw_evidence`). A write that passes one of
them the plain filter of the names it decides on has the figures held back where labels may
be, as a read does. The curator's reads decide before they look at what they were asked
for, an empty list included: the keys and ids a section asks for can come from rows the
caller is not served, the keys a failed run or the read record names, the ids the
served-read log holds and the ids a request for opinions names, so a `pin` section whose
log names only a hidden fact carries the same figures as one whose log names none. Their
reads of the served-read log and of the pins' `used` labels by name and id
(`curator.served_days_of`, `used_since`) name no label
and hold the figures back where the org may hold a labelled row, and their scans of the
namespace and its history hold them back by the request's scope: `curator.rows_tagged`,
`pinned_rows` and `citing_rows` (the worklist's changed-evidence kind also reads
`citing_rows`), the proposal counts `proposal_queue` and `proposals_filed` and the
proposals a model may be asked about (`opinion_rows`). The
reads of a namespace's event refs decide the same way
(`event_refs.cued_in_namespace`, `code_namespaces_of`, `has_cued_refs`, through
`event_refs._shown`): a ref holds no label column, so where the scope leaves out rows of the
namespace each leaves out, before its limit, the refs of a memory whose head the condition
leaves out, read by the refs' identities
([memories made stale by an event](memory-architecture.md#memories-made-stale-by-an-event)).
The memory heads read at their stored identities beside a code answer, a search hit's code
links and the out-of-date marks decide the same way under the request's scope
(`code_links.heads_by_identity`, `served_heads` and `path_hint_heads`), and so do the reads
that find those heads' memories by their code links, before the link read: it takes the
links of memories the caller is not served, so whether the heads read runs after it tells
nothing either. Those are a symbol's lessons and a code answer's path hints
(`code_plane_reads.lesson_names`) and the links `memory.for_file` reads (`for_file._linked`,
below). The out-of-date memories that `namespace.validate`, `memory.health`, a session
start's slot and an instructions plan list (`event_ref_reads.marked_memories`) are found by
the refs read above, which holds before it reads. The link read of a search hit's
annotation, of the hits a session start lists and of `memory.ask`'s code grounding
(`code_links.live_links`, through `code_link_reads._hit_links`) decides the same way, by
the scope of the hits' targets and the org, before it reads. It reads each hit's links at
the identity of the row the hit was read from, under the name that row is stored under
(`code_link_reads._identity`, `search_types.hit_row_key`, a listed row's own): a labelled
hit's in its target's derived shadow, whose name the link worker writes on the row's
links, while the hit names the target. So a labelled hit takes its code state from its own
row's links and head, never from those of the target's row at the same identity (the
shared version beside a person's kept one), and the target's `code_change_policy` decides
whether code that is gone leaves it out, since a shadow has none of its own. It finds them
by the ids of the memories served at those identities, read from `loom.memory` by its sort
key under the request's scope of the hits' targets, and then reads their links through the
`memory_id` index. Under the Postgres memory authority the ids are those of the authority's
heads at those identities under the same scope (`pg_memory.served_ids_at`), the heads of the
hits that hold a link are the authority's too, inside the read scope
(`pg_memory.served_heads_at`), and ClickHouse is read for the links alone. There the memory
heads by which a code answer's lessons, `memory.for_file` and the out-of-date marks judge a
link or a mark, and those a path hint is judged by, are the authority's as well, each at the
identity its row is stored at while it holds the id named there, under the request's scope
of the targets of the names they are stored under and once the request has decided the same
way (`pg_memory.heads_holding_at` and `pg_memory.listed_heads_holding_at`). The link table
carries no label column, and the read takes the link of another namespace's memory stored
under a hit's key only when that memory shares the id or links code beside a hit's link: a
derived shadow's kept version and a copy restored into another namespace keep the memory id,
so the index finds their links before the hits' identities narrow them, and the table sorts
by repository and path before the memory's namespace, so a granule the read takes for a
hit's link holds the links of every namespace to the code beside it. The links it keeps that
the answer leaves out, a hit memory's links into repositories the caller may not read,
decide whether `served_heads`, `readable_namespaces` and `code_change_policies` run after
it. Reading links only into repositories the caller may read would leave the kept version's
links in the read, so the read keeps every repository and holds instead. In an org that
holds no labelled row the request holds nothing back: there the rows and bytes the read
takes still grow with a restored copy's links and with the links beside a hit's, and whether
those reads run still tells a served memory's link into a repository the caller may not read
from none. The change read of `memory.changes`, and of the counts of a period that
`namespace.history_coverage` answers (`past_time.changed_keys`, `change_counts`), scans the
namespace's version range and tests the condition on the rows its granules hold, so the rows
and bytes it reads grow with another person's kept versions, the rows of a shadow's set its
caller does not read and the rows that carry a removal its caller does not hold. So do the
reads of where the namespace's history starts: over its chunks
(`knowledge.store.past_time.retained_from`), which a document read at a past time and
`namespace.history_coverage` report, and over its skill acts, which
`namespace.history_coverage` reads at an instant and for a period (`skills.first_acts`).
Each decides by the same rule before its first statement, whatever it finds: a scope whose
condition reads a label column holds the figures back, and the plain filter holds them back
where the org may hold a labelled row. By the same sort as above, a read under the plain
filter at a key in a granule at the edge of its namespace's rows reads the rows there of a
neighbouring namespace (`team-eu` beside `team`), which the caller may not reach. In an org
that may hold a labelled row the org check holds the read's figures back anyway; in an org
that holds none, nothing holds them back for those rows.

The namespaces where an unknown bare key of a knowledge get's Rests on entries, or of a
knowledge write's links, may be named (`decision_targets.namespace_hints`) are found by an
org-wide lookup (`records.namespaces_holding`) of the namespaces holding an active decision
record at the key that the caller's labels admit: the org-wide label condition on the
records under ClickHouse, and under Postgres the heads, a mirror's, a code store's and a
derived shadow's left out and each judged by its writer's memory head at the key, as every
other read of the heads is (`pg_records.namespaces_holding`). Its rows and bytes grow with
such records in namespaces the caller does not read. The walk of the first 100 holders in
name order follows it, 4 at a time (`_HINT_HOLDERS_MAX`, `_HINT_HOLDERS_AT_ONCE`): the reach
check of each, which reads that namespace's grant rows where the caller holds none, and the
read of the key's rows in each one the caller reaches, under that namespace's label scope.
It stops once it has named 3, so before its deadline a holder it does not name, one the
caller cannot reach or one with no live row at the key in the caller's read scope, takes the
place of none it names. Past the 100th holder it names no namespace: 100 holders sorting
before a namespace the caller reads, fewer than 3 of them named, keep the hint from naming
it. A failed check or read does not end the walk, so where every read fails after its wait
for a connection, as under load shedding (`ch_pool_wait_ms`, 500 ms; `pg_acquire_wait_ms`,
250 ms), each batch takes that wait, and a key's 25 batches would take about 12.5 seconds
under ClickHouse. So the walk stops at a deadline (`decision_targets._walk_deadline`): 5
seconds after it starts, and inside a source's claim, as in a knowledge write, no later than
6 seconds before the claim's 24-second block ends (`rmt_carry.lease_end`), for what the
write does there after it, since a cut block fails a write already stored. At the deadline
it cuts the checks and reads under way and names, of the holders it walked, those whose
check and read finished, never one whose did not; a key whose walk would start past it names
none. So past the deadline, the time the walk spent on holders before a readable one, of its
key and of the keys walked before it, keeps the hint from naming that one, and that time
depends on records the caller cannot read, as the request's wall time does: a bound in time,
as the 100th holder is one in count. A document's pass thus walks for at most 5 seconds, 16
checks at once; a bulk write runs the passes of 8 documents at once
(`link_effects.DECISION_READS`).

So the whole hint pass runs apart from the request, under either authority. Its statements
count in none of the request's figures (`ch.uncounted_in_request`), and the reads above hold
nothing back inside it. It reads and fills copies of the request's memos, of those bound to
its principal and of its collection limits (`request_work.memos_apart`,
`context.request_memos_apart`, `per_item_scope.bound` with `limits_apart`), so no later read
of the request skips a statement for what the pass loaded, or fails on a limits read that
failed there. Nothing its scopes let in, count or leave out reaches the run's record or the
answer's per-item entry (`request_work.uncollected`, `carries` False). The lookups run in
the blocks the lookup of an id's holders runs its reach checks in
(`id_namespace.apart_blocks` without `scopes`), so what the org-wide scope's build notes for
the caller stays the request's. The walk runs in those its read of the heads runs in
(`id_namespace.apart_read`, under a memo name of its own): the reach check of a holder, its
label scope and its read note nothing on the request, no check a repeat of the call must
pass, platform grant, audience cut, mirror mark, degraded read or check that could not be
verified. Each namespace the walk named is then checked and read again without `scopes`, so
the request takes what the check and the read of a namespace a hint names note, a check
there that could not be verified marking it answered unverified once the pass ends
(`fail_closed.noting_unverified_private`), and a namespace that read finds no live row in is
not named. A namespace walked and not named thus leaves the trace of one that holds no
record at the key, as a hidden row answers like a missing one. Once the pass ends, the run's
record takes what each namespace a hint names rests on, beside the rows the reply notes
(`request_work.note_served_aside`): each live row at the key in the caller's read scope,
with its label columns (`records.decision_rows_in_scope` with `labelled`, the hint's read
alone), its target the namespace named, a derived shadow's row with its label set. The
records the lookup found the namespace by add nothing, under either authority: that lookup
applies neither the read scope nor liveness, so their removals may be those of rows the
caller cannot read, while each live row that named the hint carries its own. A write of the
run then carries every label a hint it was shown rests on. A get reads the hints of its
parse record's keys beside its other reads, before it knows whether it serves the Rests on
list (a record of its text) and which entries a cut frontmatter keeps, so a hint it does not
serve notes its namespace too: more than the answer rests on, never less. The reach check a
knowledge read passes (`decision_mark_reads.reads_namespace`) counts a grant it could not
read as no and marks nothing. A holder whose check or read fails in the walk is left out of
the hint, as one the caller cannot read is, and the walk goes on, so before the deadline a
failure at a holder the caller cannot read takes away no hint it can read; the time the
failure took counts toward the deadline, as any holder's does. Once the walk ends, one line
counts the holders it left out and names up to 5 that no line named that day, keeping each
org, holder and error it names, so a later pass names the next, in an empty context, so no
request id or trace context rides it, and only where diagnostics are public: under private
work, or in a request a mirror marked, where `public_log` drops the request's other lines,
it logs none (`decision_targets._log_unread`). A failed lookup, or a failed check or read of
a namespace the walk named, fails the pass and names no namespace: a knowledge get then
shows its generic hint (`decision_hints_unread`).

The scans of `memory.list`, of the counts of a namespace's rows, of `namespace.worklist` and of
`memory.search`, which have no key or id to find, read by the names alone too: the label condition
sits in the statement's `WHERE` after the merge, and no label column is in the table's sort key, so
the rows and bytes each reads grow with each row the condition leaves out. A namespace with one
hidden row reads one more row than the same namespace without it, and a statement that reads a table
with no label column (a vector index, the term statistics, a derived table) reads the hidden row's
entries whatever it serves. So each decides under the scope it renders, before it reads
(`request_work.withhold_store_parts_under`). `memory.list` decides for its page and counts
(`reads.list_by_namespace` with its preview, `count_by_namespace` for the total, the today count, a
prefix's hidden count and the left-out count), for its change watermark (`namespace_version` and
`readable_shadow_version`), for the ended sessions and branches that `applies: "ended"` reads first
(`scope_ended.scoped_lines`), and for a list by score with its total and left-out count. The counts
decide in `live_tally`, `identity_tally`, `live_row_count`, `live_row_counts_by_writer` and
`set_row_counts`, the kept count's. `namespace.worklist` decides once in `worklist.waiting`, before
its first read of the rows: the curator's citing read (`curator_citing.stale_citing`) on a call that
counts the changed-evidence kind, so a call cancelled during that read or failing after it holds
back what it counted; its ranking (`worklist.ranked`), which a `count_only` call reads too, and its
served sum (`served.read_sum`, under the condition it sums by, with no requested version) decide on
their own as well, as do the served figures of `namespace.summary` and the sharing summary
(`read_sum`, `read_sums`). The review queue's key pages (`review_queue.queue_keys`, which the
worklist's decision kind also reads, and `review_queue.marked_keys`) decide before their statement.
`context.pack`'s sections that read beside its search decide too, each in ClickHouse under either
memory authority: a startup pack's count of the caller's session and branch rows that ended
(`scope_ended.own_scoped_rows`), which selects them by their writer, no part of the sort key, so it
reads every row at the names, as `scoped_lines` does; the profile sections (`profile.render`, which
a pack's `profile` section, `memory.stack` and the MCP primer call), whose read of the label sets of
the shadow's profile rows (`profile._section_sets`) takes every set there before the scope loads and
holds by the org check; and the runs manifest (`runs_manifest.fetch_manifest_rows`), which reads the
episodic rows and the session digests by the names. `memory.stack`, and a pack's `memory_stack`
section through it, decides for its pinned and recent sections (`stack._stack_pinned`,
`_stack_recent`) too, whatever its profile render held. Every vector leg of a search, the main one
of each namespace, a sub-query's, a set phrase's and the reads of other namespaces, loads its scope
through `retrieval.label.labelled`, which decides for each statement of the leg: the fact, chunk,
lexical, record and recency reads and the index, statistics and count reads beside them. The legs
that load their own scope decide where they load it: the anchor pool, the key match, the digest
descent, the query's spelling, the session and entity summaries and the summaries' entity list, the
current-state observation, a date difference's operand, the derived aggregate, the recent graph
seeds, the tiers that list the namespace first, a search at a past time with its shared vector leg.
Two reads take namespaces the legs may never reach and decide under their scope: the read of the
spellings a search's names add, over every namespace of the search
(`entities.held_entity_spellings`), and, under an audience, the read of whether a namespace of the
search or one the audience cut holds a row of one user (`audience_count._reads`), which also decides
under the scope of the label sets the audience withheld there. The entity-vector boost, the graph
stages and the identity maps skip a namespace whose rows the scope leaves out
(`graph_support.withheld`). Two reads take every namespace they are given by its name with no label
condition and load no scope, and a search can end after either without a leg: the overlay's gap read
under the Postgres memory authority (`overlay.admit`) and, under `entity_type`, the read of each
namespace's entity names of the type (`type_check.settle`, and `widen` for the namespaces read
beside the search). Each holds the figures back where the org may hold a labelled row
(`request_work.withhold_store_parts_in`). A scan under the plain filter of its target holds them
back there too, as a read at keys does: once their parts merge, the granule that holds the target's
last rows can hold its shadow's first rows. While each part holds rows of one namespace, the scan
reads the same rows whatever the shadow holds; after the merge, a hidden row among the shadow's
first rows can add a row, and its bytes, to what the scan reads. In an org that holds no labelled
row it keeps its figures, unless its request is narrowed to a user or a session ([the request
ledger](#the-request-ledger-of-labelled-rows)).

The reads that list a namespace's documents by its names decide the same way, each before its
statement, whatever it finds (`request_work.decided_scope`): a page of `knowledge.list` by time
(`documents.list_with_chunk_counts`, whose `stale`, `rests_on`, draft, protection and hidden-text
filters are terms of the same statement), a folder's entries (`documents.directory_entries`), a
stale list's `stale_since` page (`document_marks.stale_page`), and the repositories a stale list,
`knowledge.inspect` and the document checks read as a namespace's scope
(`document_parses.repos_of_namespaces`). Each reads the rows of its names in the granules it takes
and applies the condition after the merge, so a namespace whose only document is hidden from the
caller reads more rows and bytes than one that holds no document, though both answer the same
page, folder counts and cursor. A later read of the page's addresses (`documents.list_rows_at`,
the chunk counts, parse records and marks) reads under the same targets, so the list's decision
covers it. A `mine` list decides before it reads the stewardship items (`stewardship.attention`),
so it answers with the figures of a namespace that holds no document. A list of deleted documents
holds its figures back on every page, since it reads on past the documents removed for privacy.

The `stale_section` kind of `namespace.worklist` counts and lists the open marks that alarm under
the namespace's own name (`document_marks.open_count`, `open_oldest`), and a `namespace.list_mine`
row asked with `include_review_counts` counts them as `open_marks`
(`document_marks.namespace_open_counts`). A mark holds no label column, so each statement keeps one
only where the request's condition admits its document, as the stale page does
(`document_marks._served_open_set`), over the targets' own rows (`label_scope.without_shadows`),
since a worklist entry is addressed in the namespace and a row's drafts are counted under its own
name: a document carrying a removal the caller does not hold, or, while the removals are unread,
any entry whose holder it does not hold, takes no place of the count or the page. Each loads its
scope through `request_work.decided_scope`, one statement per piece of the names one form field
carries for the list's rows (`label_scope.pieces`), and label state that cannot be read fails the
read: the worklist answers the kind as unavailable, and the list answers the row's counts as null. A
stewardship item's `open_marks` (`document_marks.open_counts`) counts the marks under the
namespace's own name whole, only at the addresses whose head there the caller is served, an item
the scope hides being answered as no item before it. The weekly reminder's `stale_sections`
(`open_summary`) keeps a mark under the namespace's own name only where the condition admits its
document (`document_marks._admitted_documents`), read in the scope of no principal as the
reminder's items are.

A `repo` list, and the repository totals of `knowledge.inspect`, find their namespaces in the
org's open marks of every namespace, with no label condition and whatever namespace the caller
reads (`marks_read.repo_namespaces`, `document_marks.repo_namespaces_page`, and the mark events
`event_namespaces` reads), so each holds the request's figures back on every call, before its
first page. A `repo` list's candidates are the names those pages hold: a namespace's own name, and
its derived shadow's, which stands for its target and is gated by the target's name. It counts a
namespace the caller reads toward the cap of 200 only when one of its names holds a mark in the
repository that its label scope serves under that name, as the stale page keeps one
(`document_marks.served_mark_namespaces`), and takes its place at the first such name: a
namespace whose marks there are all on documents hidden from the caller is not listed, cuts no
other and is not noted as `repo_namespaces_capped`, a hidden mark under its own name does not move
it, and one whose only marks there sit in its shadow is listed for one the caller is served. A
target's own name is judged only where the scope leaves out rows stored under it
(`LabelScope.leaves_out`), and a shadow's name only where the scope reads a set of it and its
target's own name is not kept unread, at most 201 names a statement; where no name is judged no
judgement statement is sent. Each slice's scope is built apart from the request
(`namespace_labels.judged_apart`), in memos of its own: its label-state reads (the namespaces'
incarnations, by key) are sent for each slice, twice for a slice judged only in part, and the
candidates' scopes note nothing on the request or on the run's record.

`knowledge.inspect`'s repository totals and flag precision judge their candidates the same way,
and the namespaces of a repository's trend by the mark events the scope serves under each name
(`document_marks.served_event_namespaces`). Each count then takes only what the scope serves,
under the names and shadow sets it reads, a shadow's row only where its episode is served, and a
row under a readable shadow's name or a target whose own rows the scope leaves out only where the
condition admits its document, while a target it keeps whole passes by its name: a repository's
open code marks (`repo_open_count`), its trend's openings and closings (`daily_events`), the flag
precision's closed parts and its open marks older than the window (`precision_counts`), and the
namespace's open marks by state (`namespace_states`). An event carries no label, so a shadow's
event is judged by its episode, which carries the label of the document version it describes,
and every event by its document. A mark or event of a document hidden from the caller counts
nowhere and takes no place of either cap, and removals that could not be read leave out every row
that carries one, as under any read of the condition. Each count loads its scope through
`request_work.decided_scope`, one statement per piece of the names one form field carries
(`label_scope.pieces`).

`knowledge.inspect`'s `postings` block counts every chunk of the namespace's own name
(`chunk_terms.postings`), those left live below the tombstone a labelled write leaves when it
moves its document into the derived shadow included, where its `chunks` take the caller's
condition, so the two would differ by the chunks the caller's labels hide. The block and the
`lexical_ranks_from_text` finding go only to a caller whose label scope keeps every row of the
namespace and of its shadow (`label_scope.keeps_every_row`), decided by the label state before
the postings are read, as [a count over every document](#counts-over-every-document) is. Any
other caller, one whose removals could not be read included, is answered a null block, the rule
skipped and a `skipped` line that names no count. A label state the loader cannot read fails the
report with a 503, as the report's other reads of the same scope do.

`knowledge.inspect`'s document check and its `anchors` totals take only the live
documents the caller's label scope serves. An anchor row carries no label, so the anchor
reads (`document_anchors.broken`, `totals`) read the anchors of the names the scope
reads and keep one only where a live document the condition admits stands at its
namespace and address, as the parse reports match a record to its document
([reading a shadow](#reading-a-shadow)): the anchors of a document carrying a removal
the caller does not hold, of one in a shadow set it does not read, and those left at an
address whose document a labelled write moved into the shadow are in no finding, place
or count. A link into another namespace holds only at a live document the caller's scope
there admits, under the target's name or a shadow set it reads
(`documents.served_live_at`), so a hidden target and a missing one read alike, and a
document moved into a set the caller reads holds the link. The withheld-copy check reads
the same targets, those in a namespace the caller reads, under the caller's scope of
each, and a withheld copy among them, one in a shadow set included, is left out of that
answer. A source a document was built from (`document_links.derived_sources`) is judged
the same way, its deleted half answered from ClickHouse's rows too
(`documents.served_deleted_at`, whose moved-address term reads the shadow's owed heads
under the Postgres authority), so a hidden source reads as no longer available whatever
its stored state, and one the caller is served deleted as deleted. A place is
named from the record of the name that stores it, and its key holds that name. Each read
decides the request's store figures by the scope first (`request_work.decided_scope`),
and binds only the names the scope reads, so what it sends follows the scope and never
what the addresses hold.

Each other table that stores a shadow's rows beside its target's sorts them the same way,
under a key that starts with `(org, namespace)`: the documents with their chunks, copies,
parses, marks and links, the conversation turns and their vectors, the records and their
fields, and the evidence turns. So each scan of those tables by namespace name, with no key
or id to find, decides the same way before its first statement, or before it builds the
condition a statement takes: under the scope it loads (`request_work.decided_scope`,
`decided_terms`), under a scope it narrows first (`request_work.withhold_store_parts_under`),
or by the org where it binds the names with no scope (`request_work.withhold_store_parts_in`).
A scope over the targets alone (`label_scope.without_shadows`) reads no label set, so it
holds by the org check. The reads of threads and sessions
([conversation turns](#a-conversation-turn-drawn-from-per-item-reads)), a record query and
its history, the review queue's key pages, the curator's sections and the list, folder,
stale-page and repository reads above decide as their own paragraphs of this page say. In
knowledge: the condition the filtered reads share (`documents.documents_term`), the counts
(`own_document_counts`, `shared_document_exists`, `shared_document_count`,
`current_document_counts`, `_current_where`), the duplicate checks of `knowledge.add` and
`knowledge.dedup_list` (`chunks.find_doc_by_content_sha256`, `count_matching_chunk_hashes`,
`find_doc_duplicate_clusters`, `find_chunk_duplicate_clusters`), each leg of
`knowledge.search` (`search._common_where`, `vector_copy.candidates`), `knowledge.inspect`
(`inspect._docs`, `_live_chunks`, `_retired_chunks`), `knowledge.grep`
(`document_grep.grep_keys`), the tuning and near-duplicate reads (`tune._live`,
`near_duplicates._compared`, `section_counts`, `other_model_documents`), the past-time
reads (`past_time.retired_in_second`, `holds_imported`), the link reads
(`documents.live_uris_by_link`, `source_documents.uris_by_link`,
`document_links.derived_sources`, `item_links.witness_candidates`, `link_checks._filled`),
the parse, mark and stratum reads (`document_parses._scoped`, the other reads of
`document_marks` by namespace, `decision_strata._names`), a source's copies
(`sources.source_documents`, `count_documents`, `count_items`, `sample_source_uris`,
the counts of an assigned source's copies by its key range, `count_assigned_copies`,
`count_copies_by_source` and `count_stale_lists`, `documents.shared_items`,
`held_items`, `item_addresses`, `uris_at_address_sha256`,
`discussion_turns.precision_counts`) and the protection reads (`documents.protected_in`,
`holds_protected`). In conversations: the reads of an import's turns in
`conversation.undo_import` and the evidence recall (`evidence_recall.recall_page`). In
records: the counts and probes (`record_query.active_record_tally`, `shared_record_count`,
`records.any_decision_record`, `decision_orphans`), the assessed fields
(`records.assessed_fields`) and the precedents' record classes
(`ask_precedents.record_classes`). These scans of `loom.memory` decide the same way: the
namespace tuning reads (`namespace_tune._label`, `row_identities`), `namespace.taxonomy`'s
counts, `namespace.summary`'s type counts, which it reads before its served sum decides
(`served.read_sum`), a run's derivations (`runs.written_keys`, `observation_count`) and the
keys its report names (`usage.live_memories_by_key`), the precedents' evidence
(`ask_precedents.evidence_for`), the conflicts of `conflicts.list`
(`conflicts.conflicted_keys`, `count_review`, `list_conflicted`, `ids_in_scope`,
`count_conflict_backlog`), the target and peers of `conflicts.propose_revision`
(`conflicts.lookup_target`, `revision_rows`, which holds before the Postgres heads too), the
pending proposals of `memory.proposals` (`proposals._pending`, `count_deleted_captures`),
the duplicates of `memory.dedup_list` and `memory.dedup_collapse`
(`dedup.find_duplicate_clusters`, `find_duplicate_pairs`) and the pick of the served-reads
and credit steps under the reader's label (`usage.newest_key_ids`), which run in their
request's context and can end before its figures are reported. A status, an id, a run id
or a key without its writer is no prefix of the sort key past the namespace, so each of
these reads the namespace by its names. `memory.health` decides once, under the scope of its
namespace, before any of its parts starts (`health.handle_memory_health`): its live rows
(`health._live_rows`) and its event refs (`event_refs.cued_in_namespace`) take the namespace
by its names, its upstream count reads the namespace's edges before its walk holds, and its
conflicted count may come from the cache, so a label state that cannot be read refuses the
call before its first statement. The conflict counts that `conflicts.list` and
`memory.health` read are kept per scope, caller and audience for
`memory_conflicts_count_ttl_s`, and a decision anywhere in the namespace drops them, one on
a row the caller cannot read too, so `conflicts_ops._review_counts_cached` decides under the
scope `count_review` reads before it looks in the cache, and a count the cache answers holds
the figures back as the read that filled it did. The scratchpad's block reads of
`loom.working_memory` (`scratchpad.run_rows`, `_session_rows`, before the Postgres blocks
too) and the key reads of `loom.memory_embeddings` (`entities.row_entities`,
`procedure._load_key_embeddings`) decide the same way. The reads of a row's usage events by
the name it is stored under and its id (`usage.rejection_count`, `evidence_recorded_by`,
`session_signals`) take every event in those granules whatever their caller reads, so they
hold by the org check. Under Postgres, `memory.proposals` (`proposals_ops._admit_proposals`)
and `memory.dedup_list` hold before the wait for owed deliveries that precedes their scans,
which reads every name the scope reads.
`loom.skills`, `loom.session_briefs` with its revisions and `loom.knowledge_reports` hold
no labelled row and no shadow's row: no write path stores one there
(`declassify.NOT_REWRITTEN`), each row is written under the namespace its request names,
and a request cannot name a shadow (`naming.SHADOW_REFUSED`). No hidden row sorts beside a
target's rows there, so their scans keep their figures.

A copy of a namespace source names no namespace in its label, but it can carry a removal
entry, and it is stored in the namespace itself, so the counts by a source's key range read
it whatever their caller reads. The withheld copies that `knowledge.source.list` and
`knowledge.source.inspect` answer in `copies_withheld` are counted under the caller's scope
of the namespace over its own rows (`sources._copies_served`, with
`label_scope.removals_and`): a copy that carries a removal the caller does not hold is left
out, as every other read of the source answers it missing, and while the removals cannot be
read so is every copy that carries one the caller does not hold. The count still reads the
source's key range whole, so the request holds its figures back by that scope before the
first count statement, and by the org check where the scope leaves nothing out. A count
with no scope decides what happens to the copies, a retirement or a worker turn's room, and
counts every copy; it holds by the org check. A mirror's copies carry no label column
(`source_worker_turns.upload_label`), and `count_stale_lists` runs as private work inside a
request, which counts none of its statements.

The other answers about such a source's copies follow the caller's scope too. The `copies`
of a switch preview and the copies an acknowledgement's dry run counts
(`collection_wide_ack.exposure_of`) count the copies the caller is served
(`sources.served_copies`). A pause in `knowledge.source.update` answers its `copies` before
it is stored: to a caller whose labels may hide a document of the namespace, or could not
be read (`served_counts.counts_whole`, which notes an unread scope and never raises),
`expiring` with the two times and `counts_withheld`, with no count read, whatever the
source holds; to any other caller by the copies it is served, so `none` only where it holds
none. So a pause never refuses for the label scope, and no read fails it once it is stored.
A removal answers `copies: retiring` to a caller whose labels may hide a document of the
namespace, or could not be read, with no count read
([counts over every document](#counts-over-every-document)). The acknowledgement's counts
are shown and kept in the summary it stores but not hashed (`Exposure.hash_parts`), so a
confirmation by an admin of another scope still matches the preview.

What a turn counted, it counted once for every copy, and no statement can count it again
for one caller: the sync block's turn counts and held puts and its `profile_changed`, which
a retirement the share guard holds keeps set, the listing progress, write rate and last
good passes (`source_passes.counts_shown_to`), the turn's access counts and the unread
counts of its last full listing (`source_unread.answers`). The age pass stamps
`copies_expired_at` and clears `last_full_at` only where the source holds a copy, so those
two times go with the counts, and the list's `expired_sources_week` counts only the sources
whose `copies_expired_at` it shows. These go only to a caller `counted` by the one decision
of every count over every document of the namespace (`served_counts.counts_whole`, through
`source_passes.counts_decided` and `source_passes.counts_shown_to`): its label scope keeps
every row of the namespace and of its derived shadow, so it holds every removal entry a
copy can carry. Anyone else, a namespace admin too, is answered zeros, empty lists, no held
puts, `profile_changed` false, both times empty, no access counts, an `unread` with no
count, line or sampled row and every reason in `uncounted`, which a client shows as not
known rather than as nothing unread, and `progress.scope` `admitted` with no figure; every
caller is answered so while the removals cannot be read, and while its scope cannot be
read, which is noted `label_scope_unread` in `degraded`. The decision itself fails no op;
list's and inspect's count of withheld copies loads the scope on its own, and a load that
fails there fails the op. List and inspect mark such an entry `counts_withheld`, so its
zeros are not read as counts: the dashboard shows `Counts withheld` in place of the
`Synced` badge, no counts line and no held files for it, as for a mirrored assignment,
whose turn counts, held puts, `profile_changed` and both times no reader is shown, and the
registrant and org admins are still offered to accept the loss of a held retirement, which
the server authorizes. A namespace admin's role holds no removal entry, so it is no
exception. The decision is made before any read, from the label state, and reads no copy; a
request makes it once for each namespace it answers that holds such a source
(`knowledge.source.list_org` once for each namespace on its page), and list and inspect
make it once with their governance counts. The catalogue's card counts every copy, its
spend books every copy's writes, and its mode advice reads both, so it answers such a
caller no `documents` or `cost_30d` for such a source, no advice `signals` and no
`demote_live` move, and its progress passes no admitted figure; it decides only when the
request fills a part that reads such a figure (`items` or `mode_advice`, both filled by
default, `progress`, or `cost_30d` to a namespace admin), and reads no count or spend of a
source it withholds. A source's fields row, whose missing fields and probe flag every
reader's card shows, is kept over the copies that carry no removal entry, as the document
set counts are, so it needs no decision.
A removal's counts go as
[counts over every document](#counts-over-every-document) says, and a revocation purge's
counts and holds only to a request with no principal whose read is not narrowed
([revocation of a rolling source](source-governance.md#revocation-of-a-rolling-source)).

The reports and passes that scan a namespace decide the same way, before their first
statement, whatever their reads find. `memory.inspect`'s views, `memory.outline`'s rows by
type, digests and profile, and the rule scans of `namespace.audit` and `namespace.validate`
decide under the scope they load (`request_work.scope_and_withhold`), and their answers
count only the rows the condition admits. The audit's scan-ceiling check counts every vector
row of the namespace, as the write's flag does, so under a scope that leaves rows of the
namespace out it does not run and is named in `skipped` as `label_scoped`. In
`curator.status`, the setup checks' read of the namespace's documents
(`documents.shared_document_exists`) decides on its own, as the document scans above do; the
`stale` section's read of code links (`code_links.stale_of_served`) reads labelled rows by
the names and holds nothing on its own; the queue's counts and the rows `opinions` lists
hold by the scope, as the curator store's reads do. The scope and the org decide the store
figures once, before the first read, whichever sections a call asks for
(`curator_status.handle_curator_status`).
`curator.opinions_request` reads the chosen proposals under the scope with `FINAL` across
the namespace and decides the same way before its first read
(`curator_requests.handle_curator_opinions_request`).
`memory.sweep_expired` and `memory.reindex` read the namespace's own rows by its name alone,
never its shadow's, under the caller's removal term (`label_scope.removals_and`), and decide
under that scope too. A row a removal hides from the caller is then no candidate of a sweep,
takes no slot of its batch and is named in no sample, and under the Postgres authority
neither is a candidate whose head there is a newer version the scope leaves out. A reindex
walks no hidden row: the set of rows it walks is the same with and without one. Under the
Postgres authority, though, it reads ClickHouse's rows, so while a newer head that carries a
removal the caller lacks waits for its publication, the walk can still take the key's
earlier version, as it would had that head never been written. Its page boundaries and
`next_cursor` can also follow a vector row of a hidden key that does not carry the key's
removal. The second part reads its vectors a window at a time: the window's end, read
without `FINAL`, counts an older version of such a key until its merge, and a head vector
without the removal takes a place among the excerpts, read under `FINAL` with the page's
limit, so a full page can end at the hidden key, which `_document_rows` then leaves out. The
expiry worker has no caller and sweeps a hidden row on its own pass; a reindex leaves it to
a caller who is served it. `governance.declassify` selects the rows of the target and its
shadow that carry a dropped entry whatever the caller is served, and passes over the rest,
so it takes the org check (`withhold_store_parts_in`) before it reads.

An `insights.query` report reads one catalog table of one namespace, never its derived
shadow: the signed scope names the namespace alone. A report over `memory` or `documents`,
whose own rows carry the label columns, takes its whole namespace condition from the
caller's scope over the namespace's own rows (`label_scope.without_shadows`, rendered by
`namespaces_sql` in `server/insights/store/report.py`). The analyst profile forces `FINAL`,
so the condition reads each key's newest version: a row a removal hides from the caller
counts and names nothing, and a key whose newest version it hides is absent, as on every
read of the heads. The analyst holds a grant on `reach_removed` for this, which no report
can select. The rows of `memory_usage_totals` and `memory_record_conflicts` carry no label
column: a usage row is judged by the memory of its id, and a conflict row names a record
key whose newest record can carry a removal written after the conflict. A report cannot
test either, so it refuses those two tables to a caller whose scope leaves rows of the
namespace out, by the scope alone and before any statement, with 422 `VALIDATION_FAILED`,
`detail.reason` `labels_leave_rows_out` and the `table`. A report over any of the four
decides its store figures under that scope before its statement
(`request_work.withhold_store_parts_under`). Two channels still follow a hidden row: the
response time, and near a cap the refusal for the row, time or memory cap. The analyst's
`max_rows_to_read` counts the rows a statement reads before its condition, the hidden rows
and their older versions included, since `reach_removed` is in no sort key, so a report
close to that cap can be refused with a hidden row and answered without it. A report over
the request ledger's views loads no scope: the ledger keeps no payload of a request that
touched a labelled row ([the request ledger](#the-request-ledger-of-labelled-rows)).

A `memory.for_file` reads the keys that name the file from `files` by the names alone and
judges each key's newest version after the merge, so its reads of `loom.memory` decide the
same way, each by the scope it reads under and before its first statement, under either
memory authority (`for_file._held_terms`): the request's namespace and each extra one
(`for_file._rows_for`, through which `for_file.listing_rows` also reads the rows a code
answer lists for its files), the caller's other namespaces (`_read_own`), and the taken-up
namespaces and the caller's private notes (`_read_taken_up`). So in an org that may hold a
labelled row, and under a scope whose condition reads a label column, a `memory.for_file`
of a file only a hidden row names carries no `ch` or `pg` part in `Server-Timing` and no
statement figures in its ledger row, as one of a file no row names does; in an org with no
labelled row both keep them. The read of the file's links to code beside them
(`for_file._linked`) holds the figures back by the scope of the namespaces it reads and the
org, before it reads (`request_work.withhold_store_parts_under`): under a scope whose
condition reads a label column, and in an org that may hold a labelled row, since whether
the heads read after it runs follows the links it finds. Its own statement counts in none
of the request's figures, in any org (`ch.uncounted_in_request`). The link table carries no
label column and sorts by code path, then by symbol, before memory namespace, so
`code_links.for_paths` reads the links of every memory namespace linked to the file, a
shadow's and those of namespaces the caller cannot reach among them: its namespace term
prunes nothing inside the path's granules, and the statement's rows and bytes grow with the
links other namespaces' rows hold to the file. So a `memory.for_file` reports the same
statement count, rows and bytes whether or not another namespace's rows link to the file;
only the request's time (`app` and `handler` in `Server-Timing`, the ledger row's latency)
grows with the links the read takes. An operator finds the links read in
`system.query_log` under the op's name, with no request id.

The read of the spellings and the audience's read of user rows judge each row they read by
the label condition, so no row whose own label columns the condition leaves out decides
their answers. The read of the spellings keeps a spelling only when it names a version
whose own label columns the condition admits, a replaced or deleted one included. A held
spelling joins the names the legs bind, and the search's `identity` entry lists it. The
audience's read asks only about rows of one user that the request reads under its
audience's removals ([reading a shadow](#reading-a-shadow)).

The org-wide read of an id's holders takes every namespace's heads of the id, a kept
version's and those of a namespace the caller cannot reach too: `reads.live_heads` with no
namespace, which `id_namespace.namespace_for_id` and `namespaces_for_ids` resolve an op
addressed by id through, and `past_time.namespaces_of_id`, which a read by id at a past
time looks in; an id that is no UUID, which no head carries, reads nothing. It builds the
label scope of each namespace found holding the id, a derived shadow's target's among
them, and the reach checks of the holders follow, so inside a request the lookup runs
apart from it (`id_namespace.apart_read`, `id_namespace._holders_verdicts`). Its
statements count in none of the request's figures (`ch.uncounted_in_request`), both under
either authority. It reads and fills copies of the request's memos and of those bound to
its principal, which every lookup of the request shares (`request_work.memos_apart`,
`context.request_memos_apart`), so a gate check, an item load, an item's collection or the
publication requests that a holder's scope read makes no later read of the request skip a
statement, and the item rows those scopes load are charged to the copies'
`LABEL_ITEM_ROWS_LOADED_MAX`. It notes no shadow its scopes let in on the run's record
(`request_work.uncollected`), and nothing its scopes count or leave out reaches the
answer's per-item entry (`per_item_scope.bound` with `carries` False), while the
collection limits their item checks read stay in a copy of the request's (`limits_apart`),
so the read that serves the row reads them again, and a read that failed there fails
nothing after it. What the scopes' builds note stays in the lookup too: no handler check,
no platform grant, no audience cut, no mirror mark and no degraded read
(`request_work.handler_checks_unnoted`, `request_work.platform_access_held`,
`reach.noted_apart`, `request_work.mirror_marks_unnoted`, a `degradations.scoped` list
that is dropped), and a check they could not verify is heard by neither the request nor
its caller (`fail_closed.noting_unverified` with `apart`): the scopes are those of holders
the caller may not reach, and a mark would follow them. So a live head such a check left
out answers as no head, unmarked, in a namespace the caller reaches with the op's role
too: a miss caused by a check that could not verify on the caller's own holder answers as
a plain miss, and `namespaces_for_ids` raises no flag for it. Nothing is served, so the
lookup fails closed. What goes is the mark: it reaches no answer of an op that resolves
an id through `namespace_for_id`, only the ledger row's `server_fault`, so such a miss
counts as a clean answer, and an outage of those checks does not show in the SLOs; and
the resolver of a person's added rows (`speaker_added.Resolver`) lists such an id as
missing with no `erasure: added_rows_unchecked` entry in `degraded`. The scope of the
holder the caller reaches is built again, counted, by the read that serves its row. The
reach checks of the holders keep on the request what they note of the caller's handler
checks, platform grants and audience, and one that answered as refused because a read it
needed failed marks the request answered unverified once they end
(`fail_closed.noting_unverified_private`): the check of a namespace the caller holds no
grant in reads its grant rows, which the check of one it reaches does not. A namespace an
in-process caller of an op by id names comes from no such lookup, and its check counts
(`id_namespace.namespace_named`). So a `memory.get_by_id` keeps its figures, its answer
and its run's record the same with and without either row while the holders' grants and
the directory can be read, and a miss whose only holder is a shadow the caller cannot
reach records what a miss of an id no namespace holds records. Two reads made for a hidden
holder still mark the request, both failing closed: a holder's reach check that cannot
read a hidden copy's grant rows answers neither yes nor no, which marks the request and
turns a hit on the caller's holder into a marked miss (`id_namespace._verdicts`,
`_only_reached`), since the holder it could not judge could be the caller's own, and
`namespaces_for_ids` raises its flag for it; and the directory of soft-deleted namespaces
is read only when some namespace holds the id, so a failed read of it marks the request
only then (`id_namespace._live_holders`). Two residuals remain. The lookup judges every
head held in a shadow under one scope of their targets (`reads._org_wide`), so where that
scope's build fails a read the build does not keep (the label sets, the facts of the
namespaces their sets name, a gate check that raised, an item set) or the item rows it
loads pass `LABEL_ITEM_ROWS_LOADED_MAX`, a head of the caller's holder that a scope of its
target alone would keep can be left out beside a hidden one, and the call answers a miss.
And the lookup's work, the scope builds of every holder and the reach check of each holder
it finds, a copy the caller cannot reach among them, takes time that `app` and `handler`
in `Server-Timing` show, though it counts in none of the store figures. The org-wide scope
the lookup reads under follows the caller alone, and so do the open publication requests
naming the caller, which the scopes built inside read where they read the rows those
requests let in (`namespace_labels.scopes_read_requested`: a request whose per-item scope
serves admitted items and rows, as the transports bind an op of no census class, a write
by id among them). So both are read counted before the lookup, the requests only there
(`id_namespace._lookup_scope`): a gate check the scope's build could not verify, or
requests that could not be read, mark the request answered unverified
(`fail_closed.note_answered_unverified`) whatever the id's holders are. A caller named in
no open request reads none (`namespace_labels.open_requests_for`); one named in some pays,
once a request and whatever the id's holders, the statement that lists them and, for each,
the check of its place (`publish_requests.still_holds`), whose writer check on the
request's target notes a handler check and, under a platform grant, a
`namespace.platform_access` row. A failed read of the requests is not kept
(`namespace_labels.requested`): the reads after it read them again.

A symbol's lessons, for `code.symbol` and `code.edit_context`, and the path hint that puts
first the files of a `code.read` or a `code.grep` of matches with a current lesson for the
returned source, read the links of a file to code by its path
(`code_plane_reads._lesson_links`, whose `code_links.for_paths` reads by the path, by an
earlier path and by the path a link was made at, and `path_lessons.paths_with_matched_links`,
through `code_links.path_hint_links`). The link table carries no label column and sorts by
code path, then by symbol, before memory namespace, so each of those statements reads the
links of every memory namespace linked to the file, a shadow's and those of namespaces the
caller cannot reach among them: its namespace term prunes nothing inside the path's
granules. So they count in none of the request's figures (`ch.uncounted_in_request`), in
any org. The links they answer are those of the names the lesson read may serve a row
under, found before the links read and outside its private work
(`code_plane_reads.lesson_names`), and the reads of those links' memories after them stay
counted (`code_link_reads.current_links`, `served_excerpts`, `code_links.path_hint_heads`).
A shadow's links carry no label set, so where the names hold a shadow the links read also
answers the links of its rows of a set the caller does not read, and the heads read runs
for them. In an org that may hold a labelled row, or under a scope whose condition reads a
label column, the request holds its store figures back where the names are found, before
the links read and whatever it finds (`request_work.withhold_store_parts_under`). In an org
with no labelled row the figures the request keeps are those of the reads of its own names'
memories, so while the bound does not cut the links read, what a symbol's lessons or a
path hint adds to the `ch` part of `Server-Timing` and to the ledger row's `out_ch_*`
columns is the same whether or not another namespace's rows link to the file, a hint's too
when the read's bound runs out before the file's rows are read. An operator
finds the links reads in `system.query_log` under the op's name, with no request id. Their
time still grows with the links of the file in every namespace: `app` and `handler` in
`Server-Timing` and the ledger row's latency include it, and it spends the read's bound, a
third of what is left of `code_enrich_timeout_s` for the hint and the whole of a symbol's
lessons read's bound. Where the fixed bound cuts either read, `degraded` names
`code_index: enrichment_skipped`; a cut hint leaves the files in the answer's order, so the
files whose rows are read next, counted, are the first ones rather than those the hint
would put first, and a cut symbol's lessons read reports its lessons unread.

A read of a key's or an id's heads whatever its caller reads holds the figures back in an
org that may hold a labelled row (`request_work.withhold_store_parts_in`, which asks
`namespace_labels.may_hold_labelled_rows`, a yes when the org's label state cannot be read):
a write's head read (`get_by_key_for_write`, `heads_by_ids_for_write`,
`kind_heads_for_write`), a write's read of its writer's own shadow rows of any set (the
`own_actor` clause of `get_by_id` and the other reads above, which `memory.update_by_id` and
a share read the row they revise by), the read of a key's versions under both names
(`live_heads_of_key`, which `labels.key_pair` reads for `memory.set`, `memory.update_by_id`,
`memory.unpin` and `memory.delete` alike; `label_heads_by_identity_keys`, which
`labels.key_pairs` reads for `memory.bulk_set`; `records.active_records_of_key`;
`settling_heads_by_ids`, the shared heads of ids a change request is filed and decided on,
which also settle the open requests `memory.change_requests` lists, its open total and the
`change_request` kind of `namespace.worklist`) and a Postgres `memory.record.write` of a
key, whose transaction reads the key's head. What the write does next follows a version its
caller is not served too. So do the reads of a key's rows of one name under every identity
(`reads.served_key_rows`, which `memory.delete` reads to put back the chunks a key's rows
share, `pending_heads_by_keys`, `fact_ids_by_keys`, `key_heads_across_sessions`), the label
judge of a link's ends under both names (`reads._judged`, for `memory.backlinks`,
`memory.provenance` and `memory.export_evidence`), the heads a parked search page and a
procedure's fields are judged by (`judged_heads`, `procedure_fields`), a working-memory
block's rows under both names (`working_memory._block_rows`, and the block's Postgres
transaction, `_pg_write`), a knowledge write's read of an address under both names
(`source_claims.document_pair`), whose read of the target counts a document there that
carries a removal its caller does not hold, the shadow's runs uncounted, the same read of
each address of `knowledge.bulk_delete` (`writes._bulk_delete_served`), and a copy rule's
evaluation (`copy_rules._evaluate`), which holds them itself: its read of the rule's copies
under the destination and its shadow (`copy_rules.copies`) reads them whatever its caller
reads, and runs for an empty list of keys, where `rows_at_keys` reads nothing. A user
correction's team row (`user_corrections_ops._write_team`) and a move's read of the source's
move markers (`move._keeps_chain`) pass the plain filter to `rows_at_keys` and to the rule's
ladder (`upstream_reads._ladder`), which hold them back. Under ClickHouse a record read
under a scope that leaves removed rows out judges each record by its writer's row through
`label_heads_by_identity_keys` (`record_query.hidden_records`), so it holds them back as
well; under Postgres `pg_records.hidden_heads` judges the records inside its one statement,
which runs whether or not it hides one, and holds nothing back. In an org with no label set
and no removal entry no row is hidden from any reader, and those requests keep their
figures. Whether a write's answer carries them then tells one fact of the org, that it has
held a labelled row, which does not clear, as a keyed call's ledger row arguments tell it
(`gates.note_key_org`). Another replica learns of the org's first label set or removal entry
when it sees the org's watermark move, up to `acl_watermark_poll_seconds` after the write
that stored it (`grant_cache.org_value`); until then that replica's answers keep their
figures, as for an org with no labelled row. Private work counts no statement and holds
nothing back.

The generic reads at exact identity keys take every row there whatever any scope admits,
and their callers decide what they serve: `reads.memory_rows_by_identity_keys`, which
writes, refusals, repairs and sweeps read heads through, `live_ids_by_identity_keys`,
`clickhouse_head_versions`, and `session_writers`, which reads every row of a session. A
key names its own namespace, a derived shadow's too, and a granule at the edge of a
target's rows can hold rows of a derived shadow sorted beside it, its own or another
namespace's, so in an org that may hold a labelled row each of them holds the figures back
whoever calls (`request_work.withhold_store_parts_in`), and so do the Postgres reads of
heads that go to the authority directly and judge after (`retrieval.pool._row_values` and
the source checks of a promotion, a shared copy and an embedding). Inside a request, that
holds the figures back for a write's own read of the heads it decides on (the admission and
fence of `memory.set` and `memory.bulk_set`, `memory.delete`, `memory.clear`,
`memory.touch`, `memory.reindex`, `memory.promote`, `namespace.restore`), for a read whose
answer takes a row's class or a count from heads it does not judge (`question.ask`,
`decision.precedents`, `memory.clean_up`, `knowledge.inspect`, an erasure preview), and for
a repair that `ops.projection_failures.retry` runs. A worker's pass binds a work bag of its
own, which the check marks too; the pass's status row records its statements whatever the
mark, and no caller is served from it. A caller that judges the rows by the request's scope
passes that scope (`judged_under`), which decides as a read under it does
(`request_work.withhold_store_parts_under`), so a scope whose condition reads a label
column holds the figures back whatever this replica knows yet of the org's labels: the
earlier notes `memory.set` lists (`older_notes`), an instructions plan's heads and the
versions a move left in the shadow (`instructions_plan.read_heads`, `read_moved`), a read's
check of a session digest's sources (`summary_sources.current_summary_sources`), under
either authority, and the Postgres read of a search's values
(`retrieval.pool._row_values`). A scope only adds a hold: under the plain filter these
callers take the org check as the others do. `namespace.rollback` reads and judges the rows
of a name its caller may not read whole, the shadow and a namespace a removal hides rows
of, in private work (`namespace_rollback._unseen`), which counts nothing. `heads_by_ids`,
`own_heads_by_ids` and `served_heads_by_ids` decide by their own scope, as above, and
`heads_by_ids_for_write` and `settling_heads_by_ids` by the org check, before the key read
on ClickHouse (`reads._clickhouse_rows_by_ids`), whose own org check repeats theirs.

Those readers decide only when they are asked a key. The reads below decide before they
read, whatever they find. Each takes rows whatever its caller is served, or takes them under
a scope's names and applies its condition to the rows those names prune to, or comes first
in a caller that keys what it reads next by what such a read found: otherwise its figures,
and whether a keyed read runs at all, would follow a row the caller is not served.

These take the org check (`request_work.withhold_store_parts_in`):

- The edges of the decisions mined from documents (`decision_sources.edges_of_documents`),
  which the removal preview of `knowledge.inspect`, `knowledge.restore`, the deleted
  documents of `knowledge.list` and an erasure preview's decisions read.
- A source's decision keys (`decision_moves.source_keys`), for a narrowing and a switch's
  preview.
- A person's erasure preview (`speaker_preview.speaker_preview`), before its first read of
  the person's documents, decisions and derived rows.
- A belief-source repair (`projection_failures._retry_belief_sources`), before it reads the
  capture's rows.
- `memory.clear`'s read of every live head of its filter (`lifecycle.bulk_tombstone_scope`),
  on either authority: the bytes it reads follow the values of rows the caller is not
  served.

These decide by the scope the caller judges by (`request_work.withhold_store_parts_under`):

- A page of session digests (`summary_pages.verified_summary_page`, for `memory.digests`,
  `memory.outline` and `memory.backlinks`), whose number of pages, and which sources it
  reads, follow the digests it leaves out.
- The stewardship items a list derives (`stewardship.attention`, for `stewardship.list`,
  `curator.status`, `namespace.worklist` and a `mine` list of `knowledge.list`), by the
  request's scope of the namespace before the items are read, whose condition reads a label
  column wherever a memory's or a document's head read does: only a listed item's head is
  read, and that read holds the figures back for a hidden one, so a namespace with no item
  would otherwise keep them.
- The one target `stewardship.get`, `stewardship.assign` and `stewardship.review` address
  (`stewardship._target_events`), by the request's scope of the namespace before its rows
  are read, whose condition reads a label column wherever a memory's or a document's head
  read does: only an assigned target's head is read, and that read holds the figures back
  for a hidden one, so a key nobody assigned would otherwise keep them.
- A report's citations and a stewardship item's heads (`reads.live_revisions`).
- The writers of a session that `conversation.delete` and each `deletable` flag of
  `conversation.get` and `conversation.search` read (`session_lexical.session_writers`),
  under every name of the session's namespace, its evidence turns included.
- A write's conflict check: its first stage (`conflict_candidates.peer_candidates`),
  whatever keys the scope's index proposed, so the candidates' rows read after it, the
  Postgres heads among them (`conflicts._peer_heads`), and the pinned rows past them are
  covered, and its read of the pinned rows outside the writer's scope
  (`conflicts._foreign_pinned_rows`).
- `memory.bulk_set`'s read of the keepers an entry folds into
  (`bulk_set._bulk_identity_dupes`), before the authority's undelivered revisions are read
  under Postgres, so the check of the keepers found against their heads there
  (`bulk_set._keepers_on_the_authority`) is covered too.

A write's own head read takes the org check before the conflict check and the keeper read,
so what their scope adds is a hold under a scope that reads a label column where this
replica's check has seen no label yet.

A read of one document at an address first asks whether the namespace withholds the
address (`copy_freshness.hidden`, `copy_freshness.served`), then reads the document
`source_claims.served_document` serves (below): `knowledge.get`, at a past time too, the
passages a run at a past time was served (`past_time.passages_as_served`),
`knowledge.outline`, the chunks `knowledge.synthesize` reads of a document, both reads of a
citation check (`citations.served_revision_heads`, `citations._compared`), the check of
what a row every reader of the namespace reads may cite (`citations.first_unshared`), a
proposal's document sources (`source_claims.served_document_heads`), a write's label of
the documents it cites (`document_reads.readable_heads`) and a get's read of the address's
drafts. Under a native withhold that check reads the tags at the address, and a withheld
source's tag leaves the address out. Each of these readers passes the request's label
scope of the target to the check; a write's label builds that scope only where a native
withhold reads the tags. Where that scope's condition reads a label column, the tags are
those of one name by the check's own rule, which judges no tombstone across the names as
`served_document` does: of the target and the derived shadows the scope reads, the name
whose head (`FINAL`) the condition admits, a live head before a deleted one, then the
newest, then the target's. To them the check adds those of the target whenever the
condition admits the target's head, a deleted one included (`documents.served_tags`). A
name whose head the caller's labels hide gives none of its versions a say, and so does a
shadow whose document the caller is not served: a tagged document there withholds nothing of
the target's document served. The target's tags are those of every version, one the caller's
labels hide included, so a document that carried a withheld source's tag stays withheld
after an untagged revision, under its own name or moved to the shadow by a labelled revision
that deleted the target's. A shadow's are those of the versions the condition admits: a
version there the condition hides, of a label set the caller does not read or carrying a
removal they do not hold, is served to them at no revision, so its tag withholds nothing of
the shadow's document they read. The drafts of an address are the target document's, and the
same check withholds them where `knowledge.get` withholds the address. The heads judged are
the ones ClickHouse holds, as for the statements that leave held addresses out, and under
the Postgres authority the authority's heads as well, read as `served_document` reads them
(`documents._said_by_authority`): a name either gives a say has one, and each head the
authority's judgement picks adds its own tags. So a revision Postgres committed and
ClickHouse does not hold yet withholds what its own tags and the versions ClickHouse holds
of the names it gives a say withhold, and what the head it replaces withholds: a readable
revision over a hidden head with a tagged version below it keeps the address withheld, as
the label-blind check withholds it, and so does a tagged first revision. The tags of a
revision committed between the published one and the authority's head are in neither until
it is published. The tags read reads every row of the scope's names in its range, hidden
ones included, and the authority's head reads take the target's head whatever label columns
it carries, so each of these readers holds the request's store figures back by the scope and
the org before the check (`documents.judged_scope`): `knowledge.get`, `knowledge.outline`
and the chunks read before their first statement, and `knowledge.get` before it starts its
reads of the address side by side. The request's time and the ledger row's
`out_ch_share_wait_ms` and `out_ch_share_peak` still grow with the rows these reads take.
Under a scope whose condition reads no label column, and for the other callers of the check,
the hit filter of `knowledge.search` at a past time among them (`past_time._kept`), the tags
are those of every row of the target at the address (`documents.tags_of`). The statements
that leave the held addresses out of a search or a list (`documents.held_addresses_sql`)
take the target's rows alone, a row the caller's labels hide among them, so a document of
the shadow that carries a withheld source's tag is not left out there.

A read of a document by address that serves the caller reads the target's head at each
address whatever label columns it carries, counted in the request, and judges it by the
request's scope of the target after the read: `source_claims.served_document`
(`knowledge.get`, at a past time too, `knowledge.outline`, `knowledge.synthesize` and the
`memory.ask` and `memory.brief` answered through it, and the reads of a report's, a
correction's or a tracker item's document), `served_heads` (`knowledge.search` and
`search.query` at a past time, `run.reliance`) with `served_document_heads`
(`knowledge.citations.check`, a proposal's document source and the citation checks of
`memory.proposals`, `memory.proposal_decide`, `curator.status`, the corrections and a
`memory.set` that cites a document) and `served_documents` (`knowledge.bulk_add`, a
decision's evidence windows). Each decides by the rule of the reads at keys
(`request_work.withhold_store_parts_under`), before the read, whatever it finds: a scope
whose condition reads a label column, one that leaves out a target's row carrying a removal
its caller does not hold among them, holds the request's store figures back, and so does
the plain filter where the org may hold a labelled row. `loom.documents` sorts by namespace
name, so a granule at the edge of the target's rows can hold rows of a derived shadow
sorted beside it, which the target's read takes too. The shadow's own read runs uncounted
([one current version per key](#one-current-version-per-key)). Two more readers judge the
target's heads by its scope after a counted read, and hold by the same rule before their
first statement: `speaker_documents.served_heads`, the heads of the added documents an
`erasure.speaker_preview` reads, lists and leaves out, that a speaker `erasure.request`
checks and an `erasure.export` serves, where a head the scope leaves out answers as
missing; and `citations.first_unshared`, whose withheld-copies read and head read come
before any other hold of a `memory.set` or a correction plan that cites documents for the
whole namespace: they hold before their first read, since a citation refused for another
reason answers before any later hold would.

The reads that take a target's documents or their heads by address, counted, and judge
their labels after the read decide the same way, each by the request's scope of the target
before its first statement (`documents.judged_scope`). The readers: `documents.label_split`
(the document targets of `stewardship.assign` and `stewardship.review`, through
`document_reads.document_heads_split`, which reads every head first through
`document_reads.served_heads`, and `note_documents`), `documents.label_hidden` (the drafts
`knowledge.get` and `knowledge.list` serve, the live versions `knowledge.query` reads, the
documents `knowledge.source.inspect` names, the items `knowledge.source.consolidate` names,
the matches `knowledge.source.locate` answers, the purpose lines of a `code.draft_doc`
index page, and through `document_reads.document_heads` the documents a schema check and a
suite pin read), `documents.admitted_heads` (`knowledge.source.held`, citation credits, and
`document_state.stored_at`, which holds before its scan of the namespace's addresses),
`documents.known_uris`, `documents.revision_heads`, and `knowledge.dataset_get`,
`GET /v1/knowledge.download` and `knowledge.dataset_approve`, which read the whole
document (`documents.get_one`), the approval first and again under the source's
claim. `knowledge.get` holds before it starts its reads of the address side by
side (`document_reads._current_answer`): its marks read takes the parse record
and open marks there whatever label columns the document carries. Each holds
for a list of no address too, and `label_hidden` whether or not the condition
leaves a row of the namespace out: its caller reads the target's rows at those
addresses, counted, and may pass what that read found. A write's read of the documents it
cites (`document_reads.readable_heads`) judges them by a scope built from what it found,
the live versions a dictionary facet reads (`facet_dictionaries.served_catalogs`) leave out
a document that carries a removal entry after the merge, and a links read's head read
(`item_links_read.head_rows`) is judged by its caller: each holds the figures back in an
org that may hold a labelled row (`request_work.withhold_store_parts_in`), and one inside a
links read run uncounted holds nothing back.

The marks read `knowledge.get` starts beside its row's read checks the decisions that the
parse record at the address names, and reads them, before the read knows whether the row
at the address is the one it serves. Until then it keeps six things off the request
(`document_reads._marks_apart`): a check of such a decision that could not verify
(`fail_closed.noting_unverified` with `apart`), a `degraded` entry such as a failed
decision read, a platform grant's admission (`request_work.platform_access_held`), an
audience cut (`reach.withheld_held`), the mark of a read of a mirror that the item
checks of a decision namespace's label scope make (`request_work.mirror_marks_held`), and
what it notes for the run's record of the reply's reads (`request_work.rows_apart`): the
shadows its label scopes let in (`request_work.note_admitted`) and the rows it serves
beside the reply's.
Inside the read a held mark reads as made (`request_work.mirror_marked`,
`request_work.http_mirror_marked`); outside it, the request reads its own mark alone.
They are noted once the answer serves the row at the address. They are dropped when it serves a
shadow's document or a mirror's copy, which a marks read of its own judges, or no
document. The read builds its label scopes, gate checks and item loads in memos of its
own (`context.request_memos_apart`), since a build notes an unverified check only when it
runs, and one inside the read keeps its audience cuts off the scope
(`reach.withheld_held`): a later read of the request builds again what it takes, and
notes it. It reads login handles and collection limits in copies of the request's
(`reach.login_handles_apart`, `per_item_scope.limits_apart`), so a read of one that fails
inside it, which the request would keep, fails no later read. Its item checks ask no
source whether the caller may still read a copy past its recheck age
(`permission_recheck.deferring`): the ask would run a leg, file its `live.leg` audit row
under the mirror and keep its outcome for the request. Such a copy is withheld in the
read, and when the answer serves the row at the address and a check left one unasked, the
marks are read again after the row's read, and that read asks. So the ledger row's status
and whether it is written as a marked call's, the answer's `degraded`, the
`namespace.platform_access` and `live.leg` audit rows, the `loom.read.audience` tick, an
MCP batch entry's answer, the run's record of the reply's reads and the shadow names the
reply rewrites are the same with and without a hidden document at the address. The read's
statements still count in the request, whose figures are held back as above, and its
logs, metrics and spans are recorded, a failed grant read's warning included, until its
item checks read a mirror; from then on its work is private and they are dropped, as in
any read of a mirror.

Under a native withhold, the check of an address against it (`copy_freshness.kept`, which
`served`, `hidden` and `kept_at` call) first reads the tags of every row at its addresses
(`documents.tags_of`), counted, whatever label columns they carry, or, under a scope whose
condition reads a label column that a reader of one document passes, of the versions of the
names that scope's document is judged by (`documents.served_tags`, above), a hidden one of
the target included. An address it leaves out answers before the reads that an address
holding nothing goes on to, and those reads are the ones that hold: `knowledge.get`, at a
revision or a past time too, `knowledge.outline`, the chunks `knowledge.synthesize` reads of
a document and `GET /v1/knowledge.download` read no document at a withheld address. So the
check holds the request's store figures back before its tags read, by the scope and the org
where a reader passes one, as that reader held them
(`request_work.withhold_store_parts_under`), else in an org that may hold a labelled row
(`request_work.withhold_store_parts_in`), whichever reader calls it, and a hidden document
at a withheld address answers with the figures of an address that holds nothing. A release
or a purge of `knowledge.source.held` reads the held row its item id names before that
check, whatever the caller may read of the row's document, and holds before that read by its
scope of the namespace the row lives in (`documents.judged_scope`), as below.

A source's held values (`knowledge.source.held`) are rows of `loom.knowledge_held_items`
in the namespace the source's documents live in. A held row carries the label set and
removals of the document version it describes, and a row an older build wrote carries
none, so each item is judged by its document under the caller's scope of that namespace:
the document's newest row carries the label, which any write of the document may change.
The list leaves out an item whose document's head the condition hides
(`documents.admitted_heads`). A release or a purge answers an item whose document's
newest row, a deleted one included, the condition hides (`documents.label_hidden`) as an
unknown id: the same 404, before its confirm, a legal hold's read or a decision, and with
no audit row.

Where the scope leaves rows of that namespace out, the statement that reads a page of the
list (`held_items.listed`) keeps a held row only where the condition admits the newest
`loom.documents` row of its document, a deleted one included, as
`loom.document_label_heads` holds it, read by key at the addresses of the source's held
rows past the page's position. So a hidden document's rows fill no page, end no run of the
list's five pages and place no cursor: the items, `next_cursor` and the statements a list
sends are those of a source that holds no such row. `held_now` on `knowledge.source.list`
counts the same way (`held_items.held_counts`), so it counts no value of a hidden
document. Only a namespace admin's list counts it, since only an admin may list the
values; any other caller's list answers null and sends no count, so its cost, its figures
and its budget shape never depend on the held rows. Under the Postgres authority a
document is judged by its row in ClickHouse until its newer head is published: one the
newer head hides still fills the list's pages, though none of its values is listed, and
counts in `held_now`; one the newer head makes readable lists and counts none of its
values. A scope that leaves no row of the namespace out sends the statements it would send
with no label, which read no document.

`loom.document_label_heads` holds one row a document: its key, version, revision,
deletion, ingestion time, writer and label columns, as its view
(`document_label_heads_mv`) copies them inside every insert into `loom.documents`, and
`FINAL` keeps the newest. The rows `loom.documents` held before the view existed reach it
once: the copy migration after the table's copies them at boot, and where the migration
runner refuses that copy as too large, `loom document-label-heads-fill` copies them first
([upgrades](../operations/upgrades.md#rollback)). Each leaves out a row whose address,
by its 64-bit hash, the table holds at its version or a later one, so a rerun copies
nothing twice. It has no partition key, so the two statements read the granules
of the held addresses there, whatever months the document's versions were written in, and
no more rows than the namespace's documents; `loom.documents`, partitioned by month, would
cost a granule of every partition for each address. No view sees a delete or an update in
place, so each way a document's newest row leaves `loom.documents` keeps the table to
what is left:

- A document purge and a purge of named revisions delete rows at known addresses, then
  write those addresses' rows again from the newest row left
  (`document_label_heads.refresh`). A restore that takes itself back deletes the
  document's row here before it deletes its restored row and writes it after, so a run
  cut off in between leaves no head, not the restored row's older labels. A label
  reach's erasure deletes only versions older than one that stays, which leaves the head
  as it is, or takes a document whole through the document steps, which take its head.
- An erasure deletes the head rows of its scope in its own step,
  `document_label_heads.delete`, after the documents step, and
  `loom erasure-re-verify --purge` deletes the head rows an older build's erasure stamped
  with the documents'. A document whose newest row a user's erasure took is judged by
  another writer's older head row while the table holds it unmerged, and has no head once
  a merge has dropped that row, until its next write.
- An update in place (a people scrub, the stamp of an erased original, a user erasure's
  supersede of the versions the user's replaced) rewrites columns no head copies, or
  `superseded_at`, which the label term does not read.
- The retention window that expires the documents' rows expires each head at the
  `ingested_at` of the row it copies, the same column and window, and neither expires
  under the Postgres authority.

`tests/unit/test_document_label_heads.py` holds every function that deletes
`loom.documents` rows, and every update in place of them the statement corpus holds, to
one of these. A held value whose document has no row there is left out of both, which
fails closed: under the Postgres authority a document not yet published to
`loom.documents`; the user's erasure above; a document the copy left out because its
address's hash matched another address held at a later version, until its next write;
and a document whose row was stamped (`ingested_at`) before an erasure's census but lands,
as a publication the Postgres authority makes late, between the read of the rows that stay
and the single delete `loom erasure-re-verify --resume` sends of the head rows that
erasure left: that delete takes only heads stamped by the census, so it can take that one
with them, while a document written after the census keeps its head. The paged delete
takes only the keys each page's read found left.

Each of these reads takes that scope, and holds the store figures back by it and the org
(`documents.judged_scope`), before its first read of the held rows: a release or a purge
reads a hidden document's held row by its id and then judges it, and the list's page and
the count read past a hidden document's held rows and its row to leave them out. So neither
`Server-Timing` nor the ledger row carries a statement count, rows or bytes read that tell
such a row from none. Three channels still depend on the reads a hidden row adds: the
request's time (`app` and `handler` in `Server-Timing`, `latency_ms` on the ledger row),
the ledger row's `out_ch_share_wait_ms` and `out_ch_share_peak`, and whether a statement
stays inside a server limit, its deadline or its memory: one that does not fails the list
and leaves `held_now` null.

A document read or search at a past time decides by the same rule at its start, before its
first statement, under the request's scope of the namespace (`past_time.get_past`,
`search_past`, which the knowledge section of a `search.query` at a past time reaches too).
Its statements read rows in their ranges that the condition then leaves out: the restore
records filed under the names it reads, those of a document that carries a removal its
caller does not hold among them (`restores_after`), that document's chunks, which the legs,
the ingestion and retirement reads and the start of retained history pass over, and rows of
a derived shadow sorted beside the namespace in a granule a read takes. A search whose legs
find no hit, and a read of an address whose copy is withheld, reach no head read, so they
still hold the figures back where the scope or the org decides. In an org with no labelled
row, under the plain filter, those reads keep their figures.

Three reads scan a namespace by its names, with no key, or with a key whose writer they do
not name, which is no prefix of the sort key past the namespace. By the same sort as the
reads at keys, once parts merge the granule at the edge of the namespace's rows can hold
its shadow's first rows, so what each reads grows with a row the caller is not served.
`namespace.worklist` reads the namespace's rows by its names: the ranking statement
(`worklist.ranked`), the curator's citing rows, the open-conflict count and the listers'
reads of the other tables that store a shadow's rows beside its target's. Its handler
decides once, before its first statement, under the request's scope of the namespace
(`request_work.withhold_store_parts_under`), whichever kinds the call counts or lists. The
scope it takes to decide notes no shadow set on the run's record
(`request_work.uncollected`), and each read that serves a row takes the scope again. The
recall-echo check of an extraction (`pipeline._existing_keys_named`) looks up the keys a
fact names across the namespace's writers, and decides under the request's scope before it
reads. It takes the scope's condition too, so a fact is dropped as an echo only for a key
the caller is served a row at: a target row that carries a removal they do not hold, or a
shadow row of a set they do not read, keeps the fact, as no row at the key does. It serves
no row, so its scope notes no shadow set on the run's record either. Capture expiry's read
of the writer's waiting captures (`proposals.capture_queue`), which a
`memory.set_from_messages` extracted in its request makes before the capture writes, takes
the namespace's proposals by their writer whatever its caller reads, so it holds the
figures back where the org may hold a labelled row
(`request_work.withhold_store_parts_in`). In an org that holds no labelled row each keeps
its figures. A queued extraction's replay runs in no request, so nothing of it is counted.

The reads of a document's marks at its address decide by the same rule, before their
statement, whatever it finds: a page's open marks (`document_marks.open_reads`, which
`knowledge.get`, `knowledge.outline`, a `knowledge.search` or `knowledge.list` page,
`knowledge.covering`, `knowledge.synthesize`, `memory.for_file`, `context.pack`,
`knowledge.inspect`'s listed documents and its report's sources, and a confirm read, among
them) and a history's episodes (`document_marks.history_reads`, which `knowledge.inspect`
reads). At a derived shadow's
address the read takes the request's label condition: one shadow address holds in turn
the documents of label sets a caller may not read, and each statement prunes by the
address alone and judges an episode after the merge, so the rows and bytes it reads grow
with the episodes and open rows a hidden document left there
([reading a shadow](#reading-a-shadow)). A read of target addresses alone takes the plain
filter, or the target's own condition for a history, and both mark tables sort by
namespace name, so a granule at the edge of a target's rows can hold rows of the derived
shadow sorted beside it: it holds the figures back where the org may hold a labelled row.
The report's sources read the open marks of every document listed, whatever edges the
read found, since an edge row carries no label (`links_read.derived_from`).

An evidence export (`memory.export_evidence`) reads the whole namespace, and refuses a
request bound below it, as `memory.backlinks` does. It serves a typed link or a chunk only
beside the rows it names, with nothing that says it left one out, and `memory.backlinks`
lists a link the same way. A page reads on past the items it leaves out until it holds
`limit` items or the listing ends, and its cursor names the last item it serves, so neither
a short page that says more follow nor the cursor, which any client can decode, tells of an
item left out. A page still short after its scan budget refuses rather than answer short.
Each list of links of `memory.backlinks`, newest first, reads on the same way
(`filled_pages.filled`), so it holds `limit` links while the caller reads that many, and
so does the list of the newest 50 links `memory.provenance` serves beside a key, both ways
(`operator_edges.touching_rows`). The pages `knowledge.inspect` lists as built from a
document and the documents resting on a decision also read on past the labelled pages of
the derived shadow they leave out, and their checks keep what they note only for the rows
read up to the last one the answer stands on (`link_targets.notes_held`, [the end
read](links.md#the-end-read)): a labelled page that made a read go on leaves no recorded
check, audit row or audience cut. A link is stored under the namespace its call names, so
these reads find a labelled row's links under its target, and judge each by its other end.
`memory.provenance` answers a request bound below the namespace, which the other two
refuse. The label checks that follow judge a key by every writer's rows, so such a
request is listed only the links whose other end a live row inside its read scope holds,
whatever the row's status, that the label checks admit (`reads.keys_held_in_scope`, every
end in one read), or is a session digest key no live row holds whose session's latest
digest is proved inside that scope, as `memory.digests` lists one
(`link_ends.judged_ends`). Under the Postgres authority the key read takes ClickHouse's
copy, as the label checks do, so a row it has not received yet holds no key there; the
digest proof reads its source heads from Postgres, as `memory.digests` does. A
`memory.provenance` whose links cannot all be judged, past a scan budget, answers with
none and names `links_unread` in `degraded`, and never lists a link unjudged.
A link with an end at a key the caller reads no row of is left out, and a chunk's links
name only the keys the caller reads a row of (`reads.hidden_keys`). A chunk is cut from
its parent key's row at the chunk's writer `(agent, user_id)`, in a session the chunk does
not always name, so it is left out when the caller reads no row of that key, or does not
read one of its writer's rows of it (`reads.withheld_writer_keys`). Both reads take every
row of those keys in the namespace and its shadow under the plain filter, a deleted one
included, one per label set and, in the shadow, for the caller's rows and for every other
writer's, and judge a key, or a writer's key, by its live rows, else by its newest deleted
one (`label_scope.judged_rows`), each tested with `admits` on the memory table under the
rows the request serves: `own` admits a row the caller wrote. The chunk statement takes
the request's label condition rendered for the chunk table, which names no writer: its
own-row term finds a chunk's writer on the memory row it is cut from
(`label_scope.OWN_ACTOR_KEYS`), so under `own`, of a set that carries items, the statement
reads only the chunks cut from a live row the caller wrote in a set read on the caller's
own rows, and no other writer's chunk is read only to be left out. Under `none` it reads
no chunk of such a set. An export counts the documents of the rows its label scopes leave
out in its `include_per_item` entry
([access lists](access-lists.md#which-reads-serve-per-item-content)), and takes the scope
before it reads a page, so the entry is the same whether or not a link or a chunk matched.
A tombstone carries the label of the row it replaced, so a link or a chunk that names a
deleted row stays hidden from a caller who could not read it, and a key no row holds hides
nothing. A link with an end at a session's digest key (`summary:<session>`) that no live
row holds is also left out unless the session's latest digest is proved from rows the
caller reads, since the link names the session and its place in the chain of digests
(`link_ends.unserved_ends`). The `high` guard judges a chunk by every row it is linked to
before those links are dropped, and the audit row of a chunk it would have held back names
only the keys it serves. `memory.backlinks` checks the asked key before any other read of
the whole answer, and when the caller is not served it, answers as for a key nothing
names: `found` false, and nothing listed or counted. It still sends every read of the
answer for that key, each through a client that finds no row (`curation._FindsNothing`),
so no read goes on from what it found there: the other ends of its links, a digest's
sources, the sharing memories' classes, a dependent's versions and a resting document's
heads are never read. Asked for `dependents_only`, the count the dashboard prints before a
change, it reads the key check and the edges into the key side by side, then, for a key the
caller is served, the versions at their source keys, and nothing else
(`curation._dependents_alone`); for a key the caller is not served it counts 0 and drops
the edges it found, so the versions at their source keys are never read. Besides the key
check, the statements it sends, with their parameters, are those of a key nothing names.
The key check reads the key's rows whatever it finds; for a session digest key
(`summary:<session>`) it also reads the session's latest digest and, when it finds one,
that digest's source heads (`link_ends.withheld_digests`), so such a key whose digest the
caller is not served sends one read more than one whose session has no digest. The key
check holds the store figures back in an org that may hold a labelled row. The request's
time and the compute of the reads besides it still grow a little with the rows they read
at the key and drop.
`memory.backlinks`' `evidence_count` reads a key's memories as the evidence support count
of `memory.search` reads a hit's (`evidence_support.key_support_count`): of each identity
of the key, under the namespace and each shadow set the caller reads, the memory of its
newest version while the label condition admits that version and it is no tombstone, with
its links under its name and, for a shadow, the target, each link judged by its latest
row. It counts each turn once, however many of those names and memories link it;
`memory.evidence` lists a memory's turn once across both names. A row of the key the
caller is not served adds nothing, and neither does a deleted memory or one whose head a
revision under a set the caller does not read moved to the shadow, which leaves a
tombstone on the namespace's version. The read prunes by the names and judges the versions
after, so it holds the request's store figures back by its scope.

A session digest is served only while its source rows are, as [derived rows](#derived-rows)
describe: each read that serves one (the export, `memory.digests`, `memory.outline`,
`memory.backlinks`, the search's session leg and a context pack's `runs` section) passes
the request's scope to `summary_sources.current_summary_sources`, which takes it with no
default, so each call names a scope or `None`. A count of every live digest would tell of
those left out, so for a caller whose label scope leaves out rows of the namespace
`memory.outline` counts the digests that caller reads, to one past its page, in
`sessions_total`. For such a caller the search's session leg reads a shortlist twice as
long, so the digests it leaves out do not crowd out readable ones ranked below them.

The other labelled tables follow the same placement:

- `conversations` is append-only, so a turn's condition applies to each row. A turn of
  the thread's namespace that the condition hides reads as deleted in a session's
  numbering, so a window and a hit's ref number the same turns; a turn of the derived
  shadow it hides is not numbered at all ([a conversation turn drawn from per-item
  reads](#a-conversation-turn-drawn-from-per-item-reads)). The saved-state projection
  (`conversation_states`) and the presence checks that only decide which source serves a
  session read the names alone. `conversation_embeddings` takes the condition after
  `FINAL`. Compaction summarizes only the turns of the thread's namespace that the
  condition admits: the summary row carries no label, so a hidden turn and a turn the
  shadow holds stay live and verbatim.
- A record query takes the condition on each record after `FINAL`, and reads its field
  rows by the names alone. A query at a past record bound applies it to the version at the
  bound, so a hidden one is absent, and a record history to each version after `FINAL`,
  which keeps the last row inserted of a version. About a world time it applies to the
  record that applied, once it is chosen, so a hidden record hides its key instead of
  bringing back the record it superseded. A requirement, hypothesis or experiment record
  is its writer's own, and a write supersedes only its writer's records of the key, so the
  record that applied is chosen in each writer's line and judged there, and each line's is
  served: a hidden one drops that writer's line alone, and so does a record its writer's
  row hides, which the statement judges before its `LIMIT`. Where the record history
  starts, which a query at a past time reports, is the oldest version the condition
  admits, after `FINAL` when it reads a label column, and then only of a record the
  request reads now (`record_query._read_now`), as the read serves no other: under a
  condition that leaves out rows of the namespace, one whose current row the condition
  admits and, while the condition leaves out a removal, not an active record whose
  writer's row carries one; under any other condition that reads a label column, every
  record of the namespace and each record of the shadow whose current row the condition
  admits. The decision reads serve a record's writer's row beside it
  (`kind_records.writer_heads`) only when the condition admits the row, so a record whose
  writer's row is hidden reads as headless, as one whose row is gone. A record write reads
  that row whatever its label (`held_writer_heads`). A finding's record read takes the
  condition over the namespaces' own rows alone, never their shadows': a finding links
  only from the version its namespace holds. The record write's own read of that version
  takes the plain filter (`scoped_record_rows` with `for_write`), so a version hidden from
  its writer still moves the finding's link and retracts the stale confirmations.
- A Postgres record head is judged by its writer's memory row at the key, whose typed copy
  its record is, never by the label it stores, which its close publishes
  ([columns](#every-rewrite-carries-them)). So the head reads that serve
  (`pg_records.kind_heads`, `writer_records`, `heads_of_pairs`, `scoped_heads`, and
  `heads_by_ids` for a record query) leave out a head whose writer's `memory_current` head
  carries an entry the request does not hold, and a record history serves nothing of a
  record whose head is left out that way (`hidden_heads`). A write reads every head
  (`live_writer_head`). A record query's statement, at present and at a past time, and
  where a query at a past time says the record history starts are read from ClickHouse
  under either authority (`record_query._build_record_query`, `_build_record_query_at`,
  `record_history_start`), and judge a record by ClickHouse's published copy of its
  writer's row. So a scope that leaves out a removal first waits at the namespace's
  delivery barrier until ClickHouse holds every memory row the namespace committed, and
  answers 503 `PROJECTION_BEHIND` past the wait or while a delivery owing one is parked,
  as a proposal list does (`record_admission.admit_record_read`,
  `pg_validation.admit_review_rows`), once the query is checked: a writer's row that took
  a removal is published before the statement is sent, so its record is neither served
  nor counted. A record query at present then hydrates its page from the heads
  (`heads_by_ids`).
- A ClickHouse record that is its key's active record is judged by its writer's memory row
  at the key beside its own label: a record query, at present and at a past time, and a
  record history serve nothing of one whose writer's newest `loom.memory` row there,
  deleted or not, carries an entry the request does not hold
  ([columns](#every-rewrite-carries-them)). A record history reads that row for the record
  asked (`record_query.hidden_records`), then, unless that row hides the record, its
  versions by the namespace's name and the record's id. Before its first statement it
  holds the request's store figures back by the scope and the org, as the reads at keys
  hold them (`request_work.scope_and_withhold`,
  `request_work.withhold_store_parts_under`). Under a condition that reads a label column
  it always holds them back: its read takes the versions of other label sets at the id
  before the condition judges them, and under a removal it reads the record and its
  writer's row for a record it then serves nothing of, and for an id no record holds finds
  neither and reads the versions instead. Under the plain filter it holds them back in an
  org that may hold a labelled row, since a merged granule at the edge of the namespace's
  versions can hold versions of its derived shadow sorted beside them. In an org that
  holds none, the plain filter keeps them. For an audience the gate holds them back. A
  record query judges in its statement, before
  its `LIMIT`. While the condition leaves out a removal of the namespace, at present it
  leaves out each active record whose writer's row carries such an entry
  (`record_query._HIDDEN_BY_WRITER`). While the condition reads a label column
  (`LabelScope.reads_labels`: it leaves out a removal, or reads label sets of the derived
  shadow), at a past time it serves a record only when the request reads it now, its
  current row admitted after `FINAL` and, under a removal, its writer's row too
  (`record_query._read_now`, which under a scope that leaves out rows of the namespace
  takes the set the record conflicts quote from, `_read_records`), so a record whose
  current row was sent again above the bound with a removal or under a label set the
  request does not read takes no place either. So the page and its `truncated` are those
  of a namespace that never held the record. The request's store figures are held back by
  the scope before the statement, as the reads at keys hold them
  (`record_admission.admit_record_read`, `request_work.withhold_store_parts_under`). Under
  a removal, beside its own read the statement reads the schema's records under `FINAL`
  twice at present and three times at a past time, and the namespace's writers' memory
  rows once. A scope that reads shadow sets and leaves out no row of the namespace
  (`LabelScope.narrows` is false) admits every row of the namespace itself, so a past-time
  statement and its history start test a row of the namespace by its name and a row of the
  shadow by the shadow's records the scope reads, a set bound by the shadow's records: the
  statement reads the shadow's records of the schema under `FINAL` once more, and the
  history start the shadow's records of every schema.
- A record conflict row carries no label columns and quotes the values of the two
  records its fold compared. While the condition leaves out rows of the namespace,
  `memory.record.conflicts` takes a row only when both of its records are records of the
  namespace whose own row the condition admits after `FINAL`, neither of them an active
  record whose writer's memory row at the key carries an entry the request does not hold
  (`record_query.record_conflicts`, which reads those rows as where a record history
  starts reads them). The judgement runs before the page's `LIMIT`, so
  the page and its `truncated` are those of a namespace that never held a record the
  request may not read, and the request's store figures are held back before the
  statement (`request_work.withhold_store_parts`). The statement then reads the
  namespace's records and its writers' memory rows, once for both records of every row,
  each read of records limited by the request's schema and key filters. Under the
  Postgres authority ClickHouse's copy of the writers' rows trails their commits, so such
  a request first waits at the namespace's delivery barrier, and answers 503
  `PROJECTION_BEHIND` past the wait. The conflict read also leaves out the records of a
  user an unfinished erasure names, and under an unfinished erasure of a person's words
  whose decisions reach the namespace the decision extractor's, under any condition:
  while the erasure ledger holds such an erasure, the statement judges both records of
  every row the same way, those records left out
  ([typed records](../features/memory/writing.md#typed-records)). That statement reads
  the namespace's records, so the request's store figures are held back before it is
  sent, by the scope and the org as a read at keys holds them
  (`record_admission.admit_fenced_conflicts`,
  `request_work.withhold_store_parts_under`): always under a condition that reads a
  label column, and under the plain filter in an org that may hold a labelled row, since
  a merged granule at the edge of the namespace's records can hold records of its derived
  shadow sorted beside them. A request whose condition leaves out no row of the
  namespace, while the ledger holds no such erasure, reads the conflict rows alone and
  keeps its figures: no conflict row carries a label or is stored in a derived shadow, so
  every viewer of the namespace reads every row that read takes. A record query at a past
  time leaves the same records out in its statement, before its `LIMIT`, so its page and
  `truncated` hold none of them either
  ([typed records and definitions](../features/memory/past-time-reads.md#typed-records-and-definitions)).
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
- A working-memory get reads the block's newest row under each name, which the writes
  share, and serves the one the scope admits ([working memory](#working-memory)); a render
  and the scratchpad reads take the condition after `FINAL`. The Postgres blocks hold the
  label columns as columns of their own: a get applies `admits` to the rows it reads, and
  a render and the scratchpad reads take the condition over the columns
  (`label_scope.pg_namespaces` with no `row`) and keep one row per block before the limit.
- A read at a past record time, the change feed and the upstream reads judge the version
  that decides by its own label columns, so a hidden version reads as absent where it
  decides, one withheld for its unstated start too. A hidden delete below a readable head
  answers as the delete it is, with no value: neither brings back the version before it. A
  hidden head drops its key under its name: the past-time reads and the history read each
  key's head under each name under the whole condition and judge each name apart, over its
  own versions and bounds (`app.past_time.judge_names`), so a key whose head is hidden
  under a name answers there as one that never existed at every bound, a bound where a
  readable older version decides included, and the history serves none of its versions
  under that name. The key is still one row across its names, and a name whose head is
  hidden adds nothing to it. A read by key at a bound picks across the names as the live
  read picks a head (`WILDCARD_KEY_ORDER`): a version of a served status first, then the
  newest. The facts of the key's whole history are taken across the names whose head the
  caller may read (`app.past_time.key_wide`): a `high` version under any of them makes
  every version `high`, and an expiry that anonymized the key under any of them redacts
  every earlier version under each. The head a read by key serves today (`served_head`)
  is picked as the live read picks one: of the heads neither deleted nor past their own
  expiry, a served one first, then the newest; where none is, in the same order over
  every head. A version's `since` is `deleted` where a delete that ended the key lies
  above it: a delete under one name ends the key (`domain.past_time.key_delete`) only
  where the other name's version then, of those the caller may read, was none or a
  delete, as the live read in a namespace without the versions it may not read then found
  none, so a person's delete of their kept version, or the tombstone a labelled rewrite
  leaves on the version it moved away from, ends only its own name's versions. Each
  name's places are read from the versions the caller may read in its whole history
  (`KeyBounds.turns`), so a version it may not read is no place, wherever it sits: a
  hidden delete ends no name, and a hidden version before a readable delete under the
  other name leaves that name's version standing. Otherwise `since` is dated against that
  head and its name's bounds. A version is superseded at the first time its key moves off
  it: under its own name when any version above it counts, and under each other name
  whose head the check serves when the first a read by key would serve in its place
  counts: one the caller may read, not a delete, and of a served status where the version
  is one. Each version is placed at the time it counts from
  (`domain.past_time.counts_from`), a judged retirement at its `invalid_at`, and one that
  a newer version of its name the caller may read, or the version at the bound, overtook
  before then is never its name's version. A name whose page of versions holds none that
  counts at the bound answers for the key as cut where a version below the page could be
  picked over the version the other name serves (`app.past_time._cut_below`). So after a
  rollback that left a live head under each name, the older one answers `changed`,
  superseded at the newer one's write, whichever name's head a later write
  makes the one served today. Where the head check does not serve that head's
  name, the key answers as that name does, `pending`, `not_retained` or as a key that never
  existed, and the history lists none of its names. Where it serves that name but another
  name's head is above that name's history and its life began by the bound, within the
  settle window, the answer adds `pending` to whichever version it serves: the row the
  history lacks may be the one a read then served. The check drops only a head deleted or
  past its own expiry, so a key drops whole only when none of its heads is live, as a key
  held under one name drops with its head: a `high` key whose head is past its own expiry
  serves no version under either name. So a row the caller cannot read under one name, such
  as another writer's own row in the shadow, neither hides the key at a bound, nor dates a
  version under the other name as superseded, nor changes its `since`. One exception holds
  by design, failing closed: a hidden version below a head the caller may read under the
  same name still counts toward the key's `high` and the expiry's anonymize, as those
  facts are read by the names alone, except another person's kept version, which those
  reads leave out first (`label_scope.unkept_and`), so it counts toward neither. A second
  case, a `high` key whose newer head under one name is past its own expiry beside a live
  head under the other, holds by design too: that name drops the key, so a read at a bound
  inside the newer version's life serves the other name's older version, `current` and
  never superseded, which the live read did not serve then. It crosses no retention or
  confidentiality line: the expired version is never served, and the older one is what the
  live read serves today. A read at a bound reads a key's versions by the names alone, with
  their label columns, at most `VERSIONS_PER_KEY` under each name, and judges the version
  at the bound (`app.past_time.judge`); a holder's version at the bound is judged where it
  is resolved, so another identity's version answers. A read of named versions, such as a
  run's revisions or the versions the marks of a replaced decision compare, reads each
  version at its own bound (`app.past_time.read_versions`), with one statement for their
  versions for each slice of them that fits one form field: a hidden version takes its
  place in a page as any other version does, and adds no versions statement. The rows
  those statements read include the hidden versions, and where one of them fences a key
  the refusal probe's statements follow the answers left, as for `memory.get`. The change
  feed reduces a key's versions under each name apart, keeps a name only where its head
  is one the caller may read and passes the head check, and takes at each bound the
  version a read by key picks there; the name of the head a read by key serves today
  decides whether the key is listed.
  It reads a change as `restored` only past a delete that ended the key, as a read by key
  dates `since`, and dates a change to another name's version no earlier than when that
  version last began to be picked over the other name's (`ChangedKey.took_effect`), read
  from the versions the caller may read, or where the other name's version at the window's
  end is one it may not read, which the bounds take as none, when that version counts. A
  search at a past time reduces each name's versions apart too, leaves out a name whose
  newest version the caller may not read (another person's kept version, which it does not
  read, is never that version), carries the head of the name a read by key picks, and
  leaves out a key only past a delete that ended it, judged over the versions the caller
  may read as a read by key judges `since` (`past_time_search.as_of_set`). So after a
  labelled rewrite moves a key to the other name, `memory.get`, `memory.list` and
  `memory.changes` agree on it. The feed compares two versions the condition admits and
  counts only those; the reads that end its spans and name the keys it touched test each
  version under the whole condition, so a key that holds only versions the caller cannot
  read sends no statement. The upstream ladder lists an identity's versions under the
  target and its versions under the shadow apart, at most `LADDER_VERSIONS` under each name
  read, and ends each list above its first hidden version, or past `LADDER_VERSIONS`
  versions; it judges each version under the whole condition in SQL, as the worklist's
  change read does, and selects the label columns only while the condition reads them.
  The rule runs an identity's versions under both names as one history, so an end past
  `LADDER_VERSIONS`, or a hidden version with a readable one below it under its name or a
  list read to its limit, cuts the identity under both names, the versions of both at or
  below it left out: the run of that name below it is not known. A list whose head is hidden
  answers as missing and leaves the identity as its other list reads, so an identity's
  newest version under one name that a reader may not read, such as another writer's own row
  in the shadow, never hides or cuts the row the reader reads under the other, nor ends its
  line there, nor changes which statements the read sends. Another person's kept version is
  left out before a list is judged (`label_scope.unkept_and`), beside the shared one or
  stored over the shared line under the shadow, so it ends no list; under the Postgres
  authority the heads read beside the ladder are read under the whole condition, so such a
  kept version stored as an identity's head under the shadow is a hidden head there. A
  hidden version with nothing readable below it under its name cuts nothing: its
  name held no head the reader may read at its time, so the live read then served the other
  name's head, and another writer's older own row in the shadow leaves the identity's list
  whole. Each name's limit counts the versions the caller may not read too, as any cap on a
  read by the names alone does: in the rare list they fill below a hidden version, the
  identity is cut there. A run's receipts are matched against a ladder of each key's
  versions (`past_time.ladder`) that counts a name's list as cut only where the caller may
  read its newest version, so another writer's many versions in the shadow never mark the
  reader's list cut. The ladder judges each version under the whole condition in SQL, with
  its writer and table named, so the reader's own rows of a set read on those rows alone
  are listed as readable, as the live read serves them, and so is a row of a set judged by
  its entries. A receipt's version is superseded as a read at another time dates it: under
  its own name at any version above it, and under another name whose head the check serves
  only at one a read by key takes over it, so another writer's row under another name
  that the caller cannot read dates nothing. The ladder counts only the versions the
  caller may read toward the 512 it lists of a name's list (`LADDER_VERSIONS`), with every
  hidden version above the 512th of them, all of them for a list with fewer, and stops a
  list at 1,026 rows (`LADDER_ROWS_MAX`), twice the rows it returns with nothing to leave
  out; a list that reaches them is cut at its lowest row. A hidden version thus neither
  takes the place of a readable one nor raises the floor below which a receipt's version
  answers `none`, unless hidden versions fill a list's rows. A hidden version comes with no
  content hash, so a receipt's hash names a readable version alone. The rows of an
  identity at one version, one under each name, are one version: a receipt of that
  version answers `version`, with the readable row where the other is hidden, and with
  either where both are readable, as a read by key at that version reads it. A hidden
  version counts toward neither the identities that hold a key nor the newest version a
  key's `now` is judged at. It keeps its version and its identity, since the run may have
  been served that version, and no rung answers with it: a receipt answers `none`, where
  the namespace without it answers with the nearest readable version, when the receipt
  names it exactly, when it lies at or below the receipt's version under another
  identity, and when it is the newest version at or below the receipt's of the one
  identity that holds the key. The item's `now` is then judged under the one identity
  that holds a version the caller may read. Under a label scope whose condition reads
  label columns the ladder's statement counts the readable versions above each one with a
  window function. A version left out under a label state the
  scope read short (`summary_unread`, `shadows_unread`, `capped`, `items_unchecked` or
  `items_past_bound`) is judged as any other the condition leaves out, as every read of it
  serves fewer rows: a hidden head answers as missing whether or not it exists, and a
  hidden version cuts as on a whole read. A write therefore acts on the key as its caller
  sees it, where a request that read the label state whole might see more: `memory.link`
  into a key whose only row was left out answers `upstream_unknown`, and a record op lists
  such a key unknown or gone (`upstream_settle.key_rows`, `decision_targets.key_states`);
  an answer that turned on the left-out row would tell the caller it exists. A re-point
  (`memory.link` with `reaffirm` and `successor_key`) whose old key holds no live row the
  caller reads tombstones every author's live row of the old edge, not only the caller's
  (`upstream_settle._repoint`), under a label state read whole too; `memory.move` makes the
  opposite choice and keeps an edge while a row at the old key rests on it, one its caller
  cannot read included (`move._old_key_held`).
- Each name's line of a row is ended under its
  own name alone (`upstream.standing_lines`): a version there that no read serves, a delete
  or a status such as a same-key supersession's or a move's, is judged where it lands in
  the row's versions. One that lands while the row's newest version under the other name is
  alive at its stamp is replaced by a copy of that alive version. The copy keeps the ending
  version's number, stamp and writer, which date and name the change (`changed_at`,
  `changed_by`), and stands for the alive version (`Version.text_of`): a change serves its
  number, stamp and writer as `version_then`, `version_then_at` and `version_then_by`, and
  its number as `version_now`, its text is compared, and a dependent's claim is read as its
  writer's (`edge_term`), as are the other writers' rows a note counts. A person's delete
  of their kept version leaves them the shared one, a delete or a supersession of the
  shared one leaves the kept one beside it, and the tombstone a keyed write leaves under
  the other name (`labels.SUPERSEDED_TRACE`) leaves the row it wrote, so a label moved into
  the shadow and back leaves none of its tombstones inside the row's history. A dependent
  that stood behind the ended line's text, where it was the newer, hears the row's text
  change to the alive one's where that line was ended (`revised`), and a dependent row
  whose ended line held its newer text stands behind the alive text from then on. A version
  written under the ended name later starts its line again. A line ended while the other
  name's newest version is not alive, a delete beside it or a stated end or expiry passed,
  ends the row as it is, naming its successor, so a re-point and an edge into the key
  follow a supersession or a move. A stated end or expiry writes no version, so the rule
  ends a line where one passes on the version the row serves, up to the time it judges
  (`upstream.standing_lines`), by its own liveness (`upstream.live`), which drops a version
  past its `valid_to`, as search's live window (`reads.CURRENT_ROWS`) does, or past an
  `expires_at` the sweep does not demote; `memory.get` drops a version past its
  `expires_at` alone and keeps serving one past its `valid_to`. While the other name's
  newest version is alive there, a copy of that version follows, numbered and stamped at
  the end and written by nobody (`Version.lapse`). A dependent that stood behind the ended
  text hears `revised` there, and a change a copy makes names no `changed_by`: `revised`,
  or `refuted`, `set_aside` or `reinstated` whose run starts or ends at the copy. A write
  reads the key as live (`upstream_settle.key_rows`, `decision_targets.key_states`), so a
  re-point keeps the old edge while the other line holds the row, and the row leaves when,
  and as, its last line leaves: a delete or an end of the other line dates the departure,
  and the expiry sweep's anonymize marker a reader of both names is then served reads as
  `expired`, dated by the marker. An end that passes while no other name's line is alive
  ends the row there. A version that ends a line after an expiry passed on its newest
  version, the expiry sweep's tombstone, ends nothing more: the copy put in its place is
  marked as a lapse too. The sweep never acts on a stated end, so a delete after one is its
  holder's act and ends the line as any delete does. The passing of an end is no one's act,
  so a dependent's own claim is read without those copies (`upstream._own_claim`): an end
  on the dependent's own line, or the sweep's tombstone after an expiry, moves neither when
  the dependent last stood behind its claim nor when its state run started, and settles no
  note on its edges, while the row reads as live by the version its line serves. A reader
  of one name reads that line alone, so an end on a version it may not read changes nothing
  it hears, counts or sends. A same-key supersession can end the shared version's line
  beside a live kept one: a write reads the live rows of its key under the name it lands in
  alone (`key_supersession.live_rows`), so it supersedes the shared version and leaves the
  kept one live, which `memory.get` still serves its person.
- The worklist's change read, which picks the keys the ladder then judges, judges each
  version by its own label columns and writer and compares the versions the caller may
  read with each other alone. The ladder depends on a version the caller may not read only
  through the newest such version of a list, so a version is a change where it is readable
  and the version directly below it in its name's list of the identity is not, or the
  other way round, at the time it was written: the list then ends at it, or no longer
  does. Another writer's later write over its own hidden row, or a redaction or a delete
  stamped on such a row in place, lists nothing, and an identity that holds only rows the
  caller cannot read lists no key and adds no statement. It compares a row's versions
  under each name alone and under both names together
  (`upstream_reads.changed_upstreams`), so a kept version under one name never hides a
  change the other name's versions hold. Before it walks, and for `memory.health`'s
  `upstream_edges`, the worklist reads whether the namespace holds a counted edge out of a
  key that holds a live row the caller reads, inside its read scope, under either name
  (`operator_edges.any_counted_edge`): a labelled decision or record stores its row in the
  shadow and its edges under the namespace's own name, so an edge out of a row the caller
  may not read answers as no edge. The walk's edge reads take the same condition
  (`operator_edges._served_only`): a window's edges, where a window ends, and the edges
  into a key it is asked about, so such an edge neither fills the prefilter nor dates an
  upstream's change. The condition applies in every namespace of an org that has stored a
  label set or holds a removal entry (`label_scope.may_hold_labelled_rows` answers per
  org), and reads the namespace's rows under FINAL, about one scan of them a statement.
  There a window is one statement that also finds where it ends
  (`operator_edges.edge_window`), so the walk sends the statements it sends where such a
  row and its edge were never written. Elsewhere the reads take the edges alone. A read
  scope narrowed below the namespace that a caller passes is judged too, though neither
  `memory.health` nor `namespace.worklist` serves a token bound below the namespace today.
  Under the Postgres authority the condition judges ClickHouse's copy, so a row whose head
  there took a removal or moved into the shadow still counts until its revision is
  published. `memory.chain`, which shows one row, reads the same lists
  (`ladder_versions_by_name`) and selects the label columns whatever the condition reads,
  since it notes each version, but each list is cut alone, at a hidden head too: the chain
  times and judges a row by its own name's versions, so a version hidden under one name
  leaves a row under the other as it reads without it. Under the Postgres authority the
  heads the ladder is checked against are read by the names alone and judged by their
  label fields (`upstream_reads.pg_head_versions`): a hidden head, on label state read
  whole or short, leaves its identity no version under its name and never reads as
  lagging, even while the history holds only an older, readable version there, though a
  cut the ladder made under that name before the history holds the head still stands. The
  heads it admits are kept by name and identity, so a lag of either name's head reads as
  lagging. A statement that only names keys or versions, or reads a fact of a name's whole
  history (whether any version is `high`, the newest version an expiry anonymized), reads
  the names alone; the key's fact is taken across the names whose head the caller may
  read, and the text of a version is read again under the whole condition.
- The bounds a read at a past time judges a key by under each name
  (`past_time.bounds_and_heads`) take its newest version, its newest delete, the next
  version above the bound, the newest version's content and status, and its first write
  from the versions the label condition admits. A hidden version then neither makes the
  history look current for a readable head whose history row is missing, nor changes
  `since` or `superseded_at`: the key answers `pending` on a read by key, on the head
  check of a search, and on `memory.history`, which then lists none of its versions
  (`app.past_time.history_guard`). The set a search at a past time ranks takes a key's
  newest delete from those versions too (`past_time_search.as_of_set`), so a hidden delete
  after the bound leaves out no key a read by key serves. A hidden version first written
  before the bound does not make a key with no version then answer `not_retained`. The
  read dates a status by the version below among those versions (`status_dated`), and
  lifts a version's start to the end of a bounded correction's span only when the
  correction is the version below it among them. The statement that names the keys of
  `memory.list` at a past time (`past_time.scope_reduction`) reduces each name a key is
  held under apart and tests the whole condition on each version too, and names a key only
  when, under some name, the condition admits a version of it that may decide at the
  bound. With `known_as_of` alone that is the name's head then. With `as_of` it is the
  head too when every row of the head version starts by the world time, to the second (its
  stated start, else its temporal anchor, else the key's first write), and for every world
  time past the end of a `DateTime` column; otherwise, and for every world time before
  1970, it is any live version not below the name's last delete then. It reads the
  versions a read by key reads, another person's kept version left out
  (`label_scope.unkept_and`), so such a version decides nothing there and leaves no key
  out as `high`. A bounded correction does not change which: `memory.amend` writes the
  copy above it with a start no earlier than the span's end, and writes both in one
  microsecond. Where rows share a version, one the condition admits is enough, and the
  head the statement tests under a name, whether its rows differ (the page's
  `below_precision`) and its count of rows are those of the rows the condition admits
  (`past_time._reduced`). A hidden row of the head's version then neither turns down a
  head the reader reads nor flags the key. Under a scope that reads no label column the
  statement tests nothing by label, since the names admit every row it reads. A key left
  out takes no place among the keys a page names and checks, so the page sends the
  statements, with their parameters, and answers with the coverage of a namespace without
  it.
- The statement that reads the heads the history holds no row of
  (`past_time.heads_behind`) counts only the history rows the label condition admits under
  the head's name, so a key whose versions there are all hidden, with a readable head
  today the history lacks, adds a `pending` gap as it does in a namespace without those
  versions. Under the fence such a key keeps that namespace's judgement too: a hidden
  consolidated version does not drop it, though a read by key drops it. It leaves out the
  keys the `memory.list` page judged, so a key the page named from its other name's
  history counts once, as a read of it by its key answers, and a key a hidden head under
  that other name kept unnamed counts once: by the head the history lacks, as
  `heads_behind` alone judges it, or as below where a namespace without the hidden head
  names the key. For a list it also reads the keys the statement that names the page's
  keys (`past_time.scope_reduction`) leaves out where no name passes but, under a name
  whose version that decides at the bound is hidden, the versions the condition admits
  there alone pass, so a namespace without the hidden versions names the key: with `as_of`
  the condition must admit one of them that may decide (`past_time._admitted` over those
  versions), which with `known_as_of` alone always holds. Of each such key it reads every
  head the condition admits under each name, a deleted one too, whenever it was first
  written, with each name's newest version and newest delete of the history rows the
  condition admits and its newest version at or below the bound the condition admits; and,
  with another person's kept version left out, as a read by key takes it, whether the
  version that decides there is one the condition admits that the list's rule finds, one
  the condition does not admit, or neither, and that version where the condition admits it
  (`past_time._decides`), and whether the key is `high` under a name whose head the
  condition admits (`past_time.HiddenKey`). The list's rule, by which that namespace
  judges a key it names (`app.past_time.read_scope`), drops the versions whose first write
  the retention window has passed and decides by the newest of the rest above the last
  delete, with `as_of` the newest that holds by the world time: its start at or before it,
  or no start (`domain.past_time.world_start`). It finds that version unless it is of a
  status the list does not serve, with `as_of` it ended by the world time, or with
  `stated_dates_only` it has no stated start and is not redacted; it tests no expiry. The
  page judges the key as the list judges a key it names (`app.past_time.judge_names`): by
  the head a read by key serves today (`served_head`) and its name's head check. It counts
  the key as `pending` when that head is above every history row the condition admits
  under its name, and as `retention_window` when the window removes that head, a deleted
  one too, as the check tests the window first. Where that check serves the head, it
  counts the key as the check answers for the head of the name whose answer the list's
  rule picks (`app.past_time._picked_name`, as `_picked` picks): a name whose head the
  check serves where a version the condition admits decides at the bound and the rule
  finds it first, then a name the rule does not answer as one that never existed, as a
  hidden deciding version under a head the check serves makes it, then the name with the
  newer version the rule ranks it by: under a head the check serves, the version that
  decides there where the condition admits it, and otherwise the newest version at or
  below the bound the condition admits. So a head the window removes, under a name that
  holds such a version, beside a live head under a name that holds none, counts as
  `retention_window`, as that namespace counts it. Where the check serves that head too,
  or no head is served today, it counts the key as `pending` when another name's head is
  above that name's history and its life began by the bound, as a read by key adds
  `pending` for it (`app.past_time._hidden_answering`), and it counts each key once. The
  head check answers before the label check, so that namespace counts the key so. So the
  page counts such a key as a namespace without the hidden versions does, except where a
  hidden version decides under the name whose head is served today, and in the shapes
  below. There the judge answers that name as one that never existed, as a read by key
  does, so the page counts the other name's `retention_window` or `pending`, where that
  namespace finds the version below that the condition admits, picks that name and counts
  nothing: the page keeps the judge's rule that a hidden deciding version hides its name,
  which a read by key shares. With `known_as_of` alone and a tag filter that names a
  people tag the statement follows the naming statement, which names no key with a `high`
  version under a name under such a filter: it reads no such key, whether that version is
  hidden or not, but for another person's kept version, so the page counts the key in no
  gap, though a read by key, which takes no tag filter, can answer `pending` for it. The
  statement returns only a key one of whose heads the check answers for, and its limit
  takes every head of the last key it returns. Under a user erasure the fence drops such a
  key when a consolidation wrote a version of it under any name, hidden or not, but for
  another person's kept version, judging every version at or below the bound, where a read
  by key judges its 256 newest under each name and, below them, the readable ones it reads
  (`past_time.Head.consolidated`); that namespace drops it only for a readable one, so the
  page then counts the key in no gap where that namespace counts it. The statement runs
  with the query condition cache off, since it reads the rows the condition refuses to
  find these keys. Only a key with a hidden version counted at the bound, other than
  another person's kept version, can be such a key, so the statement groups by name and
  key those keys alone, found in the partitions written by the settle window after the
  bound. It reads the history's range three times, the second time only the granules of
  those keys where the range holds at most 10,000 of them, the third time only those
  partitions, and the heads twice: the heads of the grouped keys, which it judges by key,
  and every head of the range. It holds the set of the history's keys, one row a grouped
  name and key and one a grouped key, the heads of the grouped keys, and the first 1,000
  heads it returns, with the rest of the last key's. Beside the fence, five counts and one
  read of a page still differ from that namespace's. A key so counted takes no place among
  the 1,000 keys a page judges without listing, where that namespace names and judges it,
  and its heads take places among the 1,000 heads the statement reads, which bound the
  keys it counts, where that namespace counts it beside them. The page ranks the names of
  such a key from the statement's figures, reading none of its versions, so its count can
  differ from that namespace's count in these shapes. Where a name's versions at the bound
  fill the list a read by key reads, 256 the condition admits or 512 in all, and none of
  them decides, that namespace answers as `cut` under a name whose head the check serves
  (`app.past_time._cut_below`). Where those 512 are all hidden, it ranks the name by no
  version, where the page ranks it by the newest version below them the condition admits:
  under a name whose head the check answers `not_retained` or `pending` for, since it
  answers before it decides, and under a name whose head the check serves, where the
  newest of them counted is a delete or in a life the window removed, since the rule then
  decides nothing. With `as_of`, the page takes a bounded correction (`memory.amend`)
  whose span ended by the world time as a version that ended then, where the rule passes
  over it to the version below. With `stated_dates_only`, the rule finds a version with no
  stated start at or below the newest version an expiry anonymized, which it answers as
  `redacted`, where the page takes it as withheld unless that version is redacted itself.
  The page ranks by the list's rule where a read by key ranks by its own, which hides a
  version past its expiry at the bound and serves every status about the record alone and
  the live ones about a world time, so where the two rules find different versions under a
  name, such as one past its expiry at the bound, the page counts the name whose answer
  the list picks, as that namespace does, and a read by key can answer for another. Under
  a tag filter that names a people tag, a key whose `high` version is a hidden one, but
  for another person's kept version, which it leaves out as a read by key does, counts in
  no gap, where that namespace names the key and counts it. Under a per-item scope the
  statement keeps each head by its label columns (`keeps`) before the page picks the one a
  read by key serves today, where that namespace's page judges the key by its newest
  readable version at the bound (`lists`), which differ when the key's label set changed
  between the two. A page that counts such a key reads the erasure ledger to judge it,
  where that namespace reads the key's versions to judge it instead. Both statements still
  read every version in the scope's range, hidden ones included, with their label columns,
  and the naming statement with `as_of` their start columns too, so their rows and bytes
  grow with hidden versions: the request holds its store figures back by its scope
  (`past_time.keys_at`, `past_time.heads_behind`), a page that names no key too. A hidden
  head that keeps a key unnamed, where a namespace without it names the key, also adds a
  statement: the erasure ledger read after the heads statement, which a page skips when it
  judged every head that statement returned. The page's store figures are held back under
  such a scope, so only its time shows the statement. Some keys whose deciding version is
  hidden are still named, read and then dropped: with `as_of`, a key whose head starts
  after the world time and whose readable live version does not decide, which also answers
  with a `cut` gap and counts toward the 1,000 keys a page judges without listing when its
  newest 512 versions under a name hold fewer than 256 readable ones and none of them
  decides; a key whose head version holds a readable row and a hidden one under one name,
  where the read takes the hidden one; and a key whose readable live row shares its
  version with a hidden delete below the head, when the walk reads the delete first, which
  is rare. A key readable at the bound whose every head today is hidden is named too, and
  the head check drops it. One key the read lists is not named: a hidden version a restore
  wrote with a snapshot's older first write, the head at the bound, whose first write the
  retention window has passed but not that of a readable version below it. The read drops
  the restored version before the rule that picks the deciding version runs and serves the
  one below, while the statement judges the restored head. The set a search at a past time
  ranks (`past_time_search.as_of_set`) takes each key's head at the bound, whether its
  rows differ and its count of rows from the versions the condition admits too, under each
  name apart for a request that reads a shadow of the namespace
  (`past_time_search._by_name`), and keeps a key, or a name of it, only when the condition
  admits a version of it that may decide then, judged as the naming statement judges it
  (`past_time._admitted`). A hidden head that starts after the world time, above a version
  the caller may read that holds then, then changes neither the version a leg ranks, nor
  whether the key is ranked, nor the places of the other keys. A key whose deciding
  version is hidden takes no place among the candidates, as a read by key answers it as
  one that never existed, except with `as_of` where its head starts after the world time
  and a version the caller may read is live: the set ranks that key and the guards drop
  it, as they drop it in a namespace without the hidden version. As the naming statement
  does, the set leaves out one key a read by key serves: a hidden version a restore wrote
  with a snapshot's older first write, the head at the bound, whose first write the
  retention window has passed but not that of a readable version below it, which a read by
  key drops before the rule that picks the deciding version runs to serve the one below.
  Under two names, a name whose deciding version is hidden counts for nothing, and the set
  ranks the key by the other name's version where a read by key serves it. Whether any
  version is `high`, and the newest version an expiry anonymized, are read over every
  version: each only leaves a key out. A version tagged `consolidated` leaves the key out
  when it is at or before the bound, hidden or not, as the list's gap statement judges it,
  where the guards judge each name's 256 newest versions and the readable ones read below
  them (`app.past_time._by_meaning`), or when the condition admits it; a hidden one after
  the bound changes nothing. A key the set leaves out for a hidden version (one that
  decides, one that is `high` or that an expiry anonymized, or a hidden consolidation at
  or before the bound) is still ranked when the versions the condition admits pass the
  set's tests alone and the head check answers for the key before the label check: one of
  its readable heads today is not a delete and lies above every version of its name the
  condition admits, or the retention window removes one. It tests the window at a horizon:
  the second it is built plus a margin, the deadline of one attempt of a leg
  (`ch.caller_shaped_read_deadline_s`, the smaller of the read class's deadline and
  `ch_caller_shaped_max_execution_s` where each is positive), but 30 s at least. A head
  only falls due as time passes, and the guards judge at their own instant after the legs,
  which a leg's deadline does not bound: a leg waits for its slots first, an attempt may
  be retried, and the shared legs run after. So with a window in force the guards refuse a
  search whose set tested a readable head today against the window once they read past its
  horizon (503 `BACKEND_UNAVAILABLE`, reason `search_outlived_horizon`): the refusal
  depends on the time, the caller's label scope and the window alone. The set reads those
  heads from `loom.memory FINAL` and joins them to the keys after the grouping, with the
  label condition in their aggregates alone. On ClickHouse, for a request that reads a set
  of the shadow, the head of a row key whose stored head is another person's kept version
  is taken from its history below that version, as the guards take it
  (`past_time._heads_taken`). For a request that reads a shadow, the statement that judges
  each name apart (`past_time_search._by_name`) joins them onto each name's row before the
  rows are grouped by key, judges each name's readable head today against that name's
  versions, and the key carries the head those tests pick over the versions the condition
  admits. Its picks put first a name whose readable head today the head check serves and
  whose head at the bound passes the set's tests, is of a life the window has not passed
  and, under `stated_dates_only`, states its start, as a read by key serves a version it
  finds before any other answer, and finds none of a name whose head today the check
  removes, drops or finds the history behind, or, under the Postgres authority, whose head
  today is another person's kept version: where the window removes the namespace's head, a
  hit shows the shadow's version though the namespace's is newer. Under the Postgres
  authority that holds for the pick alone: a read by key leaves that whole name out, while
  the statement still counts the name's `high` and consolidated versions, its anonymizing
  expiry and its deletes, so a shadow with any of those can leave the key out where a read
  by key serves the other name's version. The anonymizing expiry is tested against the
  highest of the names' heads, which no pick moves. A key a delete ended after the bound
  is kept where a readable head today answers for it too, as the guards count it before
  they read the delete. The guards then count it `pending` or `retention_window`, as a
  read by key answers it and as a namespace without the hidden version ranks and counts
  it, so the gap counts, the candidates and the statements are that namespace's whenever
  the guards answer. The set judges every readable head today against the versions it
  reads, and the window at its horizon, so it can rank a key whose head the head check
  then passes, which the label check drops in turn; and under a user erasure the fence
  drops such a key for a hidden version a consolidation wrote, as it does on a list. A key
  the tests over every version keep through its other name is ranked by that name's head,
  where a namespace without the hidden version may rank it by the hidden version's name,
  so its place among the candidates can differ though the guards count it alike. Under a
  scope that reads label columns the set reads them on every version of the scope, and
  with `as_of` their start columns too, so the rows and bytes it reads grow with hidden
  versions, and the request holds its store figures back by its scope
  (`request_work.withhold_store_parts_under`). Where the namespace's history starts, which
  a read at a past time reports as `before_retained_history` and `retained_from`, is read
  under the whole condition on each version (`past_time.oldest_version`,
  `before_retained_history`), and a read that found only versions the condition leaves out
  at the bound asks it as a read that found none. Those statements pass over the versions
  the condition leaves out, so they run as private work under the op's name and count in
  no `Server-Timing`. The statements that read the versions of a key a read asks for
  (`past_time.versions_at`), its bounds (`past_time.bounds_and_heads`) and the identity a
  read by key widens to (`past_time.holders_at`) read the ones the condition leaves out
  too, since the guards judge the version that decides whatever the caller may read, so a
  request whose scope can leave one out holds its store figures back, and so does one
  under any scope in an org that may hold a labelled row ([reading labelled
  rows](#reading-labelled-rows)). The reads of a key's versions (`past_time.versions_at`,
  and `past_time.versions_naming` for a read of named versions) cap each key under each
  name at 256 versions the condition admits: under each name a key's versions are read
  newest first until 256 readable ones or 512 rows (`past_time.LIST_ROWS_MAX`) are taken,
  so a hidden version neither takes the place of a readable one nor fills the list, and a
  name with fewer than 256 readable versions returns every hidden one too, up to 512 rows.
  A read of named versions (`app.past_time.read_versions`) reads each key once: the
  statement groups a key's versions under each name by the lowest version asked at or
  above each and keeps each group as a read at that version keeps a list, so a version in
  the lists of several versions asked is read once, and each version asked takes from
  those rows the versions a read by key at that version holds (`past_time._pages`). A
  hidden version comes with its value, stored text and JSON text empty, and the other
  columns drawn from its content (entities, concepts, files, evidence, grounding, the
  reasons and the hashes) at their defaults, since nothing serves it: it keeps the columns
  the rule, the erasure fence and the condition read. Whether the caller's identity holds
  the key is judged by the readable versions read alone, and a read is `cut` when none
  decides and a name's list holds 256 readable versions or reaches 512 rows
  (`app.past_time.judge`). The erasure fence and the guards' test of a search's candidate
  for a version a consolidation wrote judge the readable versions read and, of the hidden
  ones, those among the 256 newest under their name at the bound
  (`app.past_time._judged_whole`), so under the fence a hidden version below them drops no
  key; the set a search ranks still leaves a key out for a hidden one at any depth, as
  above. The 512 rows of a list hold its name's newest 256 rows whatever their labels,
  which is what a read with nothing to leave out walks, so the version that decides there
  is read here too, and a key whose every version is hidden answers from the head check as
  a key that never existed. A key whose every version counted at the time asked is hidden
  and passed over, under a head the caller reads, answers as one with no version counted
  there (`pending`, a `cut` list, `not_retained` or `no_recorded_assertion`), as the
  namespace without them does (`domain.past_time.decide`). Only a list that reaches 512
  rows with fewer than 256 readable versions depends on its hidden versions: it is `cut`
  when none of its rows decides, and a served version with no readable one below it
  among them has an undated status, as a read of the newest 256 rows whatever their
  labels answers, since that read is full too.
  One case answers otherwise than that read, and as the rule gives: a readable bounded
  correction below the newest 256 rows, whose span lies after the world time, lifts the
  start of the version above it past that time (`domain.past_time.decide`), and that read
  never reaches the correction. Where that version is readable, the list can be `cut`
  where that read serves it with an undated status; where it is hidden, it no longer
  decides, so the list can serve a version below it where that read answers as for a key
  that never existed. A read by key at a past time widens past the caller's own identity
  when that identity's newest version at the bound under each of the namespace's names is
  one the condition leaves out (`past_time._holds`), as `past_time.holders_at` judges
  every other identity and as a read with no time field falls back past a hidden head of
  its own. `namespace.rollback` is bounded by the oldest version the caller reads of the
  namespace and its derived shadow: of a name it reads whole every version stored under
  it, read by that name with no label condition (`history.earliest_version_in_namespace`),
  and of a name whose rows it may not read each version the condition admits
  (`history.earliest_readable_version`). The upstream notes and the marks of a replaced
  decision read a served shadow row under the shadow's target
  (`upstream.RowRef.under_target`): a condition whose target is the shadow holds none of
  its label sets and reads every row of it, and the row's edges are stored under the
  target. Each row is still answered under the name it was served from, with the marks of
  its own text, so a kept version and the shared one at its key are marked apart. They are
  dated together: a kept version stored under the identity of the shared one keeps its
  `memory_id`, so the confirmation reads both as one memory's versions, and a mark is
  dated by the newest of them the caller may read. One it may not read answers as missing,
  as in the ladder above: the shared one is dated by its own versions. The list of
  replaced decisions a process keeps for every reader of a namespace holds the target's
  decisions alone, so a decision stored in the shadow marks no memory.
- At a past time, `memory.get`, `memory.list`, `memory.history`, `memory.search`,
  `memory.changes` and `namespace.history_coverage` leave out the rows of the shadow's
  kept sets the request does not read (`label_scope.unkept_and`) where they read a key's
  versions by the names alone and group them: in the versions, the bounds, the search's
  as-of set, the list's naming statement (its reduction) and the grouping of the keys it
  leaves out for a hidden version in `past_time.heads_behind`, the change aggregate, the
  ladder a run's items are read as served by, the holder a read with the `*` agent or a
  widened read takes, and the keys the fence of a user erasure drops for a version a
  consolidation wrote, as the read by key judges that fence over the versions it read. The
  reads that test the whole condition on each row (the history the list's heads are
  checked against, the start of retained history, the change read's narrow pass and span
  end) leave such a version out already. Among the versions they group, such a reader gets
  the answer a namespace that never held the kept version gives: it is no delete, bound,
  change, `high` version, named key, ladder rung, holder, as-of head or fenced key. Nor is
  it a head: a row key keeps one stored row, so a kept version stored over a readable
  version or delete under the same name and identity is that name's stored head. On
  ClickHouse, the heads `memory.get`, `memory.list`, `memory.search`, `memory.changes`,
  `namespace.history_coverage` and the guards of `memory.history` check, those of the keys
  a list reads for a hidden version among them, take the head of such a row key from its
  history instead: its newest version the term keeps, judged under the whole condition
  once taken (`store.past_time._heads_taken`). The reader then gets the readable version's
  value at a time before the delete, and the delete after it, as where the kept version
  was never written. A row key whose history holds no version at or above its stored head
  gives no head, and the key is dropped under that name, as for a version the history does
  not hold yet, which may be a delete. That guard sees only a history behind the stored
  head: a write cut off between its row and its history row below a kept head the history
  holds is not seen, and the history's newest version the term keeps stands in for it.
  Under the Postgres authority those heads are read under the whole condition, the
  authority's for the reads by key and ClickHouse's stored heads for the changes and the
  keys a list reads for a hidden version: where one is another person's kept version, that
  name adds nothing to the key, and a key held under that name alone answers as one that
  never existed at every bound and is no change. A search ranks the key by the as-of head
  the term leaves it, and then judges it under each name (`app.past_time.read_ranked`). A
  kept version under another name than the shared one leaves the shared one's head as it
  is. A holder whose past-time read reads the kept set is served the kept version or the
  shared one as a read by key picks across the names (`app.past_time.judge_names`). A
  holder that reads the set only on its own rows, a set that carries items under
  `include_per_item: "own"` or one read on its own rows alone (`LabelScope.own_only`),
  reads the versions of it that it wrote: `loom.memory_versions` names each version's
  writer, the term leaves no such set out (`unkept_and` renders for that table), and the
  condition judges each of its rows by its writer. A reader an open publication request
  admits to the kept version reads it at no past time, since the history and the heads
  read beside it render no requested version under either authority: such a reader gets
  the shared version. Every other hidden version stays among the key's versions, hides the
  key where it decides and labels it `high` when it is. A request that reads a set of the
  shadow sends the term whatever the shadow holds, with an empty list when it holds no
  kept set the request does not read, so whether the shadow holds another person's kept
  set changes no statement and no column it reads, only the values it binds and, past one
  form field of sets, how many parameters bind them; a request that reads no set of the
  shadow reads none of its rows and sends no term. The rows a statement reads still
  include the shadow's kept rows, which the term drops after their granules are read.
  The reads at keys and the change read hold the request's store figures back
  (`request_work.withhold_store_parts_under`), so those bytes grow in the `ch` part of
  `Server-Timing` only for a statement whose request keeps its figures, such as the as-of
  set of a search at a past time whose legs rank no key. On a shadow read whole, and on
  one read short (`capped`) under the Postgres memory authority, which keeps the sets in
  Postgres, the term binds the loaded kept sets the request does not read in as many
  parameters as they take, tested with `has` (`ch_params.one_of_unfolded`), so
  `label_set_id` is read whether the list is empty or not, and the query condition cache
  can hold the statement's filter, which it never does for a filter that holds a subquery:
  a change read that touches few keys reads its range's granules once, not at every run.
  On a capped shadow whose sets are stored in ClickHouse, a subquery of `loom.label_sets`
  replaces the bound list, so a kept set the loader did not reach is left out too: it
  reads the shadow's sets that hold a kept entry and that the shadow's term does not read
  (removed, carrying items, or holding an entry the request does not hold), less the
  checked per-item sets that term binds, and binds no other person's set. The condition
  cache then holds the filter of none of the statements the term is in, so for such a
  reader a change read reads its whole range at every run. A kept set the term does not
  name stays among the versions under its name and is judged as any hidden version is, so
  it still hides the key under that name where it decides: one past a capped shadow's cut
  under the Postgres memory authority; on a shadow read whole, one stored since the
  request's copy of the shadow's sets was loaded, until the org's label-set watermark
  moves or the copy's TTL passes; and on a shadow read whole or a capped one under the
  Postgres memory authority, a removed kept set, which the loader does not load, where the
  subquery of a capped shadow under ClickHouse leaves it out. Nothing caches the answers
  of these reads, so `kept` is no part of `cache_key`.
- A document read at a past record time (`knowledge.get` with `known_as_of` or `revision`,
  and the ingestions `knowledge.search` with `known_as_of` judges its hits by) finds a
  document's newest ingestion live then, or the newest that records the revision asked,
  among the chunks of the namespace and of each derived shadow it reads, and then applies
  the condition: a document whose newest ingestion the reader may not see answers as one
  with none, never with an older ingestion (`knowledge.store.past_time`). Another person's
  kept revision is no ingestion of the document for a reader who does not read its set:
  the reads leave out the chunks of the shadow's kept sets the request does not read
  before they find the newest (`label_scope.unkept_and`), so such a reader gets the answer
  a namespace that never held the kept revision gives. Its holder reads it as any ingestion
  live then under a mode that reads its set; under per-item `none` or `own`, which renders
  as `none` on `loom.chunks`, a kept set that carries items is left out for its holder
  too. Every other hidden ingestion stays and hides the document where it is the newest.
  The term is sent whenever the read names a set of the shadow, as every read of a capped
  shadow whose sets are stored in ClickHouse does, since its term judges the sets in SQL;
  so the statement text never depends on whether anyone keeps a revision. On a shadow
  loaded whole, and on a capped one under the Postgres memory authority, it binds the ids
  of the loaded kept sets the request does not read, an empty list when there are none, in
  as many parameters as they take, tested with `has` as the memory reads above test them
  (`ch_params.one_of_unfolded`), so `label_set_id` is read whether the list is empty or
  not; on a capped shadow under ClickHouse's label-set store it reads, in a subquery of
  `label_sets`, the shadow's sets that hold a kept entry and that the shadow's term does
  not read, and binds no other person's set. A kept set the term does not name is not left
  out, and its revision hides what is older: one stored since the scope's copy of the
  shadow's sets was loaded, on a shadow loaded whole, until the label set watermark moves
  or the copy's TTL passes; under the Postgres memory authority, one past a capped
  shadow's cut; and on a shadow loaded whole or a capped one under the Postgres memory
  authority, a removed kept set, which the loader does not load, where the subquery of a
  capped shadow under ClickHouse leaves it out. Each serves less, never more. `kept` is no
  part of `cache_key`: nothing caches the answers of these reads.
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
that takes `label_scope.every_row` without its reason in `PLAIN_SCOPE` or builds a
`LabelScope` by hand. A function reads the tables of each module string it uses, and of
each string of its module that one is built of: joined with `+`, changed by `replace`
(made across the whole string, the strings it and its replacement are built of included)
or another method, or handed to a call. It does not follow a string imported from another
module past the tables that string names itself, the statement a called function builds,
or the keys of a dict.

### Waiting for publication

Under the Postgres memory authority a read of ClickHouse first waits until ClickHouse holds
what was committed ([the barrier](storage-authority.md#search)). A read made for a caller
passes its label scope to that wait (`pg_validation.admit`, `published_reads` and
`admit_review_rows`, each with `scope`, the request's scope of the namespaces it reads). A
read that loads the scope for the wait alone loads it as one that serves no row
(`pg_validation.caller_scope`, `label_scope.unnoted_scope`), so the wait notes no shadow
on the reply and no platform grant on the call's audit rows. A gate check that load makes
still notes the namespaces the audience cut, as every gate check of the request does. A
name the scope reads whole waits at its barrier, every revision of it included. A name
whose rows it may leave out (`LabelScope.leaves_out`: the derived shadow, and the
namespace itself where a removal entry the caller does not hold lapsed or the removals
could not be read) waits for the revisions the scope admits alone
(`pg_validation.admit_readable`). A wait over every namespace of the org, which no read
made for a caller takes, waits at the barrier under a scope too. A read also serves the
derived shadow of each target whose label sets its scope reads on `loom.memory`
(`label_scope.reads_shadows`), those it reads on the caller's own rows alone included, and
a labelled write is stored there. A shadow the read does not list waits for its caller's
own revisions alone (`pg_memory.own_unpublished`, below); one it lists waits as follows.

A probe first finds whether those names hold anything to judge
(`pg_memory.unpublished_any`): one statement that stops at the first owed delivery, parked
delivery or delivery marker of each name, whoever reads it. Only when it finds one does a
second statement judge them (`pg_memory.unpublished`): the owed deliveries of those names
and, on a replicated ClickHouse, their delivery markers, each judged in SQL by the label of
its journal row (`label_scope.pg_namespaces`), a revision whose journal row is not found
kept, and for a read that names or refuses a parked write, whether one of them holds a
parked delivery. It reads name by name, each name one range of the index of the deliveries
still owed, of the parked ones and of the markers' key, so a backlog in other namespaces
does not slow it. It reads at most 1,000 rows of each kind in each name, whoever reads
them, each one probe of its journal row, the parked ones in the order their index holds
them, so none is sorted, and past those parked with their payload cleared, which that index
does not tell apart. A name holding more than 1,000 owed deliveries or 1,000 markers,
whoever reads them, or names holding more than 1,000 the caller reads in all, are read
again until the deadline, and past it the read answers 503 `PROJECTION_BEHIND`. That is the
bound's trade-off: past 1,000 owed deliveries or markers in a name the read lists, the 503
says the backlog is that large, whether or not the caller reads them, as the wait for every
revision of that name refused under such a backlog, and a retry is answered once it drains.
A parked delivery does not drain, so a name holding more than 1,000 parked ones, those
parked with their payload cleared (which never send) not counted, holds a parked write for
the read, whoever reads them and, for `memory.search_trace`, whether or not they are of a
live head: the read names `writes_parked` and a review queue refuses. The names share one
deadline, `LOOM_PG_PROJECTION_WAIT_MS`, which the time of the probe and of the statement
does not count toward. On self-managed replicas the read confirms only the markers of the
revisions it keeps; on SharedMergeTree one of them makes the read sequential. Both
statements pass over every revision of those names, so the wait runs as private work.

A search's overlay also passes its caller's read scope to that wait (`admit_readable`'s
`read`; [search](storage-authority.md#search)). Under `own_user` the statement keeps only
the revisions whose journal row carries the caller's user, and under `own_session` also
its session, judged by the journal row's own columns beside its label, so another user's or
session's revision holds no wait and names no `writes_parked` for that search, below the
same bound. The statement reads each journal row through a lateral subquery with `LIMIT 1`,
one probe of the journal's primary key, so a condition on the user does not make the
planner hash every partition of the journal.

Below that bound, a revision the caller does not read that ClickHouse lacks, has not shown
on every replica, or whose delivery parked, holds no wait, answers no 503, names no
`writes_parked` in `degraded`, refuses no review queue and withholds no dedup cluster's
`bulk_revision`; the read serves what ClickHouse held before that write, except where it
judges a row by its key's head (a search's validation, below). The reads that judge rows
by every label set stored, of a search trace's hits that name no row and of the keys a
run's row stores, ask Postgres for such a revision of a set no longer stored, or, when
they judge a chunk hit, a chunk written to the shadow that no confirm has seen, and serve
none of those hits or keys while one is ([reading a shadow](#reading-a-shadow)). A
revision the caller reads still holds the read, and answers 503 past the wait. One that
parks while the read waits for it refuses a review queue, and names `writes_parked` for a
read that names parked writes (for `memory.search_trace`, only while it is its key's live
head).

A derived shadow a read serves but does not list waits for its caller's own revisions there
alone (`pg_validation.admit`, `pg_memory.own_unpublished`): the owed deliveries and the
delivery markers whose writer is the caller, and for a read that names or refuses a parked
write, whether one of the caller's deliveries there is parked. A delivery names who
committed its revision (`memory_deliveries.actor`): the commit's writer, its audit row's,
which is the token's actor (`provenance.writer_actor`). A copy's journal row keeps its
earlier writer's `actor` instead, as a tombstone or a pin does, so the caller's delete of
another writer's memory is waited for, and another writer's deletes of the caller's
memories are not. A delivery's clear writes its marker with the writer the delivery names
(`memory_unconfirmed.actor`). One statement reads them, as private work, with no probe
before it: each name one range of the writer's owed deliveries, of its parked ones and of
its markers (`memory_deliveries_owed_writer`, `memory_deliveries_parked_writer`,
`memory_unconfirmed_writer`), at most 1,000 rows of a kind. Neither the statement's cost
nor its answer turns on another writer's rows. Past 1,000 of the caller's own owed
deliveries or markers in a name, the read is read again until the deadline and answers 503
`PROJECTION_BEHIND` past it; past 1,000 of the caller's own parked ones, it holds a parked
write. Another writer's revision in that shadow, whether or not the caller reads it, holds
no wait, counts toward no bound, names no `writes_parked` and refuses no review queue: the
read serves what ClickHouse held before that write. So a read right after its caller's
labelled write, or a write kept for its caller's person, reads that write, as it reads an
unlabelled one. A read with no writer on its token, or whose scope reads no set of a shadow
it does not list, sends nothing for that shadow. A delivery or marker that names no writer,
as an older build leaves it, is no one's. A review queue (`memory.proposals`,
`memory.dedup.list`) lists the shadow its scope reads a set of, so another writer's
proposal or duplicate there holds it as above; `memory.dedup.list` leaves out one whose
sets it reads on the caller's own rows alone, where it waits for the caller's own.

A caller that waits for every revision of its names, whatever its caller reads, says why
beside the call, and `tests/unit/test_reads_wait_for_readable_revisions.py` lists each
with its reason: a write that decides over every row (`memory.apply_everywhere`'s undo,
`memory.user_corrections.accept`'s team row, a copy rule's evaluation, a team promotion's
groups); the reads of a namespace's records under a scope that leaves out a removal
(`memory.record.query`, at present and at a past time, and `memory.record.conflicts`),
which judge a record by its writer's row and so hide it only once ClickHouse holds that
row; and a pass with no caller (the curator's worklist counts, a rollback's pass after its
answer).

A `memory.search` reads from Postgres the gap of each namespace its scope reads whole and
overlays it ([search](storage-authority.md#search)): every row of such a namespace is one
its label scope admits, so every delivery its overlay's cap and wait count is one too.
Which deliveries of a namespace whose rows the scope may leave out the caller reads is told
by their journal rows, which the gap statement does not read. The search therefore decides
from the scope alone, loaded before any read (`pg_validation.caller_scope`), that such a
namespace has no gap read and no overlay, and it waits there as the reads above wait
(`pg_validation.admit_readable`), on the deadline the overlaid namespaces wait on. Below
the same bound, a revision the caller does not read changes neither whether the search
overlays or waits, nor its deadline, nor whether it reads sequentially, names
`writes_parked` or asks a replica for a marker, nor the statements it sends outside that
private wait. That costs three things. Every write the caller reads in such a namespace is
waited for, whoever wrote it, rather than overlaid, so a slow publication lane can answer
503 `PROJECTION_BEHIND` there. A parked write the caller reads is named in
`writes_parked` but is not scored from its staged vectors. And a scope whose removals
could not be read, or number more than `LOOM_LABEL_REMOVALS_MAX` (`summary_unread`), may
leave out rows of every namespace, so no search of that org is overlaid. No gap read
covers a derived shadow either: in each one the search serves that its scope reads a
label set of, it waits for the caller's own revisions alone, by their writer, as the
reads above wait for a shadow they serve and do not list, and names a parked live head
of the caller's there in `writes_parked`. So a search right after the caller's labelled
write reads it, and another writer's revision there holds nothing. That wait ends at
the same deadline, so a slow publication lane can answer 503 `PROJECTION_BEHIND` past
`LOOM_PG_PROJECTION_WAIT_MS` right after the caller's labelled write.

A search then judges each hit by its key's head, as a read by key does: a hit whose key's
head the caller's scope leaves out answers as one of a key with no head, as `memory.get`
answers that key, whatever the head holds and whether or not it is published
(`pg_validation.Verdict.HIDDEN`). It is dropped, so the older revision ClickHouse still
holds is not served, and it is not counted in `stale_dropped`. A key is one row across
a target and its shadow ([one current version per key](#one-current-version-per-key)),
and a labelled write stored under one name deletes the key's version under the other
(`labels.SUPERSEDED_TRACE`), which ClickHouse serves until the deletion is published.
So a hit whose head under its own name is such a move's deletion answers so too when
the key's head under the other name is one the scope leaves out that is live, or
newer than that deletion, whatever it holds; otherwise the count would follow a write
the caller does not read. A deletion no move made decides as any deletion the caller
reads, whatever the other name holds, and so does a deletion newer than a deleted
head under the other name. Its place is filled as a stale hit's place is. Whether
the check reads the rest of the remainder, what it counts in
`stale_dropped` and the names it reports rejected or replacing are decided as if such hits
were served. Where only their places send a page on, or leave it shorter than it is if
they were served, it reads the rest as private work that judges as the request did and
keeps what it notes to itself (`namespace_labels.judged_apart`): no count or
`Server-Timing` part counts it; only the search's time grows by it
([search](storage-authority.md#search)). So `stale_dropped` does not tell a
key with such a head from one whose readable head still shows the document,
and of the statements validation sends, only its counted journal statement does
(`pg_memory._same_content_below`): it reads a key whose readable head holds the document's
content above the document's version, and no key with such a head. A passage whose
row its hit names is judged by that row's head, so a head the
scope leaves out under another session of its writer changes neither. One whose row the
hit does not name is judged by its writer, as no session is known to judge it by: when no
head the scope admits cuts it, it answers as hidden, uncounted, if the writer holds a head
under some session the scope leaves out, whatever that head holds, deleted or expired too,
or a move's deletion there whose key's head of that session under the other
name is one the scope leaves out that is live or newer, and as stale, counted,
if it holds none. For such a passage alone, `stale_dropped`,
whether validation sends its second, counted heads statement (`_reads_on` on the page as
it is if hidden hits were served) and the rejected name and replacements it reports
(`served_kept`, `named_replacements`) can tell a writer holding a head the caller does not
read from one holding none. A check that read could not verify marks the answer the
server's, as a links read's does: its rows fill no place, so an outage can leave the page
short. The page is the one served once that head is published only where the refill picks
what the ranking would: a page with no name fills a place in rank order, as it fills a
stale hit's, under none of the ranking's per-key, session, summary or speaker limits.
`memory.search_trace`, the recent-first and anchor-first tiers, a parked page and
`memory.ask`'s pool drop such a hit uncounted too.

### The key-axis probe

Under `LOOM_MEMORY_SEARCH_KEY_AXIS=auto` a memory search also ranks its fact leg by the key
embedding when the namespace reuses its keys: when the share of its keys held by more than
one live row, import keys left out, is at or above
`LOOM_MEMORY_SEARCH_KEY_AXIS_AUTO_REUSE_SHARE` (`retrieval.key_axis.key_axis_auto`). One
statement over the target's live rows in `memory_embeddings` computes the share without the
condition; no row of the shadow counts. The process caches the share per org and namespace
and reads it again in the background once `LOOM_MEMORY_SEARCH_KEY_AXIS_AUTO_TTL_SECONDS`
old.

Only a request that reads every row the probe counts is decided by it
(`key_axis.reads_every_row`): its read scope is the whole namespace, and its label scope
leaves none of the namespace's own rows out (`LabelScope.leaves_out`). The shadow rows a
request reads beside the target decide nothing, since the probe counts none. Any other
request is decided off, the value distance alone, and its search never waits on the probe:

- a token or a request bound below the namespace (`own_user`, `own_session`, a token pinned
  to a user), a request made for an audience, which reads only rows of no user, or a read
  scope that does not resolve;
- a label scope that leaves out rows of the target itself: an entry of a lapsed removal the
  request does not hold, or a removal summary it could not read
  ([lapsed removals](#lapsed-removals)).

The removal summary is the org's. A failed read of it, kept as failed for
`LOOM_ACL_WATERMARK_POLL_SECONDS`, or an org holding more than `LOOM_LABEL_REMOVALS_MAX`
entries, leaves out every row that carries one in every namespace of the org, so every
authenticated search in the org ranks without the key axis until a read succeeds, and an
org past the bound never ranks on it under auto. That is the decision failing closed.

A row such a request cannot read could move the share across the threshold. A writer who
holds the share at the threshold and then writes a key would learn from the decision, in
`retrieval_work.key_axis` or in the ranking, whether a row it cannot read already holds
that key, and a key names a fact. A request with an explicit `key_axis`, or a deployment
set to `on` or `off`, is decided by that value, which no row moves.

The share is a corpus statistic of the namespace, kept once for every reader of it
(`LABEL_SCOPE_EXEMPT`), rather than a share over each request's readable rows. Over one
reader's rows it reads otherwise: in a namespace of 30,000 rows whose keys are reused across
100 users at a share of 0.062, which turns the axis on, no user's own rows reach 0.05
(median 0.003). A share kept per label scope and read bounds would also run the statement
once per scope and TTL, in a cache of 50,000 entries.

The statement runs as a task with an empty context (`contextvars.Context()`): it carries its
own query tag and the org's quota key, counts in no `ch` part of the waiting search's
`Server-Timing` and in no figure of its ledger row, and none of its spans is under the
search's trace. Each decision is noted on the request's work as the leg takes it
(`request_work.note_key_axis`), and a search's reply reports, in every mode, the notes for
the namespaces it searched in `retrieval_work.key_axis`: `off` when any of them ranked
without the key axis, `on` when every one ranked with it. It names what the legs took,
whatever the cache, the threshold or the mode says by the time the reply is built, and
never the share, which a caller who writes keys could read before and after its writes to
count the keys it does not read. A search no leg of which noted a decision names the
request's `key_axis` or a fixed mode, and nothing under auto. The namespaces a search takes
up rank by decisions of their own, which `retrieval_work.key_axis` does not cover: it says
nothing of how the `taken_up_results` were ranked.

A request decided by the probe reads every row the probe counts, so the decision depends on
no row it is not served. The first search of a namespace in a process waits on the
statement, so every timing that search reports includes the wait: `app` and `handler` in
`Server-Timing`, `retrieval_work.stage_ms`, the coverage's `ms`, the ledger row's latency
and `out_stage_ms`, and its `loom.search_trace_log` row. Later searches read the cached
share and wait on nothing.

### Lapsed removals

A grant or setting change hides rows in place: no row is rewritten, moved or embedded
again. The lapse rule reads the org's primitives (`namespace_labels.primitives`): each
namespace's incarnation and default label, the working namespaces, the collection tree,
the collections granted to everyone and to the public, the org-readable code namespaces,
and the repositories whose audience grants name the public, with each branch that takes
the readers of one. Each comes from its own cache and moves with its own watermark, so
every replica applies a change within `acl_watermark_poll_seconds`, or
`grant_cache_ttl_seconds` where no watermark is written. A collection is granted to
everyone when it or an ancestor holds the grant (`label_scope.target_grants`), walked up
the tree as the gate walks it (`collection_tree.lineage`), while a public grant reaches
only the collection it names. The audience grants are read only when a name the rule asks
about is code, and grants that cannot be read refuse 503 rather than decide a removal. A
labelled write reads the same facts to decide its removals
(`namespace_labels.target_grants`) but no incarnation, which its label takes from its
evidence, so it adds no statement to the cached reads. An entry lapses when:

| Change                                                                           | Entries that lapse                                                               |
| -------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| `everyone` revoked on a collection, or on one above it                           | `everyone` entries of it and of each one below it that holds no grant of its own |
| a collection moved out from under a parent granted to everyone                   | its `everyone` entries                                                           |
| `public` revoked on a collection                                                 | its `public` entries                                                             |
| `public` dropped from a repository's audience grants                             | its `public` entries, and those of each branch that takes its readers            |
| the org's public grants turned off                                               | every `public` entry of the places the org's public grants reach                 |
| a code namespace no longer org-readable                                          | its `org_readable` entries                                                       |
| `public` granted on the target, or added to its repository's audience grants     | the target's `everyone` and `org_readable` entries                               |
| `public` granted on every namespace of a working target's default label          | the target's `everyone` and `org_readable` entries                               |
| the org's public grants turned on                                                | the `everyone` and `org_readable` entries of each target the public then reaches |
| the target's default label narrowed                                              | its `default_label` entries for the names it left out                            |
| the target made a working namespace whose whole default label the public reaches | the target's `everyone` and `org_readable` entries                               |
| the removed namespace erased                                                     | every entry of the earlier incarnation                                           |

The same rule over the primitives before and after a change (`label_scope.with_change`,
`newly_lapsed`) names the entries the change would lapse. A dry run reads it
(`namespace_labels.lapse_preview`): `grants.revoke` with `dry_run` for `everyone` or
`public`, the dry run of a grant to `public`, whose confirm hashes the entries
(`lapse_entries`), the default label's dry run, and `code.repo.set_access`'s dry run of
a change that adds or drops `public` in a repository's audience grants, over the
repository and each branch that takes its readers. Unlike those, the org's public grants
switch (`org.set_public_grants`) has no dry run and reads no `lapse_preview`: the
confirm the dashboard asks before turning it on or off warns instead that labels resting
on what the public reads may apply again. A preview reads the summary entries
that name the namespaces the change reaches, or those of the targets it changes, at most
`ENTRIES_READ_MAX` (100,000) or one more than `label_removals_max`, the larger. A read
that meets the bound logs the org and refuses 503 rather than undercount; only an org
past `label_removals_max`, whose rows with an entry every read already hides, meets it.
The preview lists each target with the rows its newly lapsed entries hold by estimate.
The estimate is the summary's, over the target and its derived shadow, so it can count
shadow rows the caller cannot read; an entry no count has estimated yet adds nothing, and
its target is listed as not counted (`counted: false`), its rows a lower bound. A target
is listed only when it holds rows, or entries not yet counted, and the caller reads it
(`authz.row_reach` answers yes): a target the caller does not read, or whose reach cannot
be verified, leaves no name, count or absence in the reply, and one whose reach cannot be
verified marks the answer as the server's. The gate is asked about 16 targets at a time,
in order, and none of its checks is kept for a repeat of the call. The
list is cut at `LAPSE_PREVIEW_TARGETS_MAX` (200) after that filter, and the gate is asked
about no batch past the one that lists the 201st target. The default label's dry run
applies both settings it changes, the default label and `working_for`, before it counts.

A copy carries no label column as stored: it computes its own from what the source row
passes on (`labels.label_for_copy`), so a removal the source carries, lapsed or not, stays
in the copy's label or in its removals. A copy is labelled as its writer's write into the
destination citing the source row, under the writer's rules and the destination's facts
as its `memory.set` reads them: the caller's for `memory.copy_to` and
`memory.cross_promote`, and for a copy rule's copy its owner's, the person on whose
standing the rule runs. The evidence is the source namespace's entries, its default
label's, every entry of the row's label and the holder of every removal it carries. A
person's own reach stands in for what it reads where the destination does not label
people's writes, so a person's copy there, a copy rule's among them, leaves the source
namespace itself out; every other copy, a bot's among them, names it. A copy whose label
holds a person's entry is that person's row, filed under the person as any such write is.
A labelled copy is stored in the destination's shadow after its label set and removal
entries are written, and supersedes the key's live version under the other name, one the
caller is not served as private work (`labels.supersede_others`). Before anything is
written, a copy a caller asks for is refused where a live version of its key at its
identity, under either name, is locked (423 `LOCKED`) or pinned (409 `PINNED_CONFLICT`),
naming nothing of one the caller is not served, and where a pinned row of another identity
in the destination holds the key, as the caller's `memory.set` is; a copy rule's run
writes over no live version but its own copy, and the owner's run takes a row its caller
is not served for none, proposing over such a copy under a new id and beside another
memory under the other name ([copy rules](copy-rules.md#outcome)). A copy whose label
cannot be stored is refused with the label rule's reason (`label_too_wide`,
`derived_from_mirror`), the copy rule's refused item for a run. A copy
whose writer has no principal behind it, a caller with none bound to the request or a rule
whose owner names no subject, is labelled as [a derivation leg's](#derivation-legs) row is
(`labels.derive_label`), which names the source.
A copy does not carry items, so a source row whose label carries them is never copied:
422 `derived_from_mirror`, with no namespace named.

### The removal summary

`label_removals` holds, per entry, `est_rows`, a planning estimate of the head rows that
carry it, and `cleared`, set once a verifying count found no row carrying it, an earlier
version of a head included: `memory.history` and the `as_of` and `known_as_of` reads
serve those versions under the same predicate. A head's chunks, embeddings and fields go
with it, so the estimate counts them, and the earlier versions and derived rows that
carry the entry, only for an entry no head carries. Neither decides a read: the predicate
applies every lapsed entry, cleared or not. A dry run reports the estimates.

The `label_upkeep` worker keeps the estimates. Each pass reads, per org, the entries due
a count, the oldest count first and at most `RECOUNT_ENTRIES_PER_PASS` (500): those no
count has estimated yet, those last counted a day ago or more, cleared ones included, and
those a count cleared within `RECHECK_SECONDS` (900, three passes). For each target one
statement counts the rows of the target and its shadow that carry each entry, head rows
apart from dependent and derived ones, with `FINAL` on a `ReplacingMergeTree` table and
`max_execution_time` 120 (`COUNT_SECONDS`) for the whole count. It reads every table
whose rows carry `reach_removed` (`label_sets.CARRYING_TABLES`, which `loom reconcile`
reads too) but the link ends, which `item_links` counts. Memory heads, document heads,
working-memory blocks and thread heads are counted in Postgres under its memory
authority, where reads find them. A target is started only with room left in the pass for
its count and its daily read. Each counted entry is written back whole by a waited
insert: cleared with no row, live with its count otherwise. A cleared entry rows carry
again is re-opened, and once a day per target the entries its rows carry and the summary
lacks are added with their counts; each is counted in `loom.labels.summary_repaired`. An
added entry moves the org's removal watermark, as a write's new entry does, since no
process holds it yet; a pass's clears move it once per org, after its last target of the
org, since a clear decides no read, unless an added entry's move already followed them. A
process writes no summary entry for a row that carries an entry its summary holds live, so
a row written while a count ran is not counted and its write does not re-open the entry.
Once every process reads the clear, a write that carries the entry re-opens it; a row
written before that lands within a write's time, and the rechecks within `RECHECK_SECONDS`
find it and re-open the entry. A recheck that finds no row writes nothing, so a write's
re-open stands; a cleared entry is written again at its daily count. A count that fails or
times out, or a read of what a target's rows carry that meets `CARRIED_MAX` (10,000)
entries, leaves the target's entries as they were, and an org whose due entries cannot be
read is left for the next pass; the pass goes on with the next target or org. Before it
writes, the recount asks the erasure ledger for an erasure unfinished since it read the
entries that may reach the target, and leaves such a target as it was: the erasure deletes
its entries, and the write would bring them back. A target left as it was rests for an
hour in the worker's process: the due read leaves its entries out, so they take no other
entry's place and no pass time. A pass starts at the org the last one did not finish (the
pass's resume cursor), so an org whose counts outlast a pass keeps no later org from its
count. The recount moves `counted_at` at every count it writes, so an erasure replay does
not date the summary's writes by it: each entry is written with the rows that carry it,
which date the write. `label_upkeep.rebuild_target` recounts every entry of one target and
every one its rows carry; a read at its bound, the summary's or the rows', refuses rather
than recount a part.

## Computing a write's label

`memory.set`, `memory.pin`, `knowledge.upsert` and the working-memory writes compute each
write's label once, in the op's wire handler, before any lock or retry
(`server/memory/app/labels.py`, with the pure rules in `server/memory/domain/labels.py`);
`memory.bulk_set`, `memory.import` and `knowledge.bulk_add` compute one per entry ([each
entry of a bulk write](#each-entry-of-a-bulk-write)), an ingest op one per item it
stores ([ingest writes](#ingest-writes)), and `memory.import_evidence` one per call for the
chunks it stores ([evidence imports](#evidence-imports)). Internal callers of the same write
paths compute none. Which ops, workers and statements store content, and how each labels
it, is held by the [derivation census](#derivation-census).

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
  (`loom namespace set <ns> label_person_writes=true --apply`) and a collection's admin
  with `collection.settings_set` or the Governance tab of its settings dialog: the
  write-label path reads it by the target's name, a collection's as a namespace's;
  elsewhere the person's own reach stands in for them, and nothing of the run is looked
  up. In such a target a run that lost reads, continues one or cites one in
  `derived_from_run` refuses the write 503 `derivation_pending` until the person writes
  from a new run that neither continues nor cites such a run (a source's upload is refused
  422 `derivation_required` with `cause: run_incomplete` instead, as that one document,
  [ingest writes](#ingest-writes)), and a personal agent's write that names no run of its
  own and sends no `derived_from_run`, `derived_from` or `labels` is refused 422
  `derivation_required` with `setting: label_person_writes`, on every op;
- the run the write cites in `derived_from_run`, once the writer may cite it: a run of its
  own family, or of a bot that names the writer its companion writer, begun within
  `LOOM_RUN_READS_RETENTION_DAYS`. That bot's run must hold a read, in it or a run it
  continues. The writer's own run that read nothing adds nothing: with no other evidence,
  the write is stored as content from outside Loom. Any other run is refused 422
  `derivation_unknown`, with one body for every case;
- each `derived_from` item the writer reads (`memory:<namespace>/<key>` or
  `knowledge:<namespace>/<source_uri>` on the memory writes, a source document on
  `knowledge.upsert`): its namespace, the namespaces that namespace's default label names,
  and the entries and removals of the item's own label. An item the writer may not read
  adds what a missing one does: nothing. An item named twice is read once, the items of
  one namespace are read together, by their namespace and label columns alone, and
  `knowledge.upsert` refuses a list longer than `knowledge_derived_from_max` before
  reading any of it. A document is read at its live head, whatever revision the write
  names: documents keep no label per revision, so the head's is the one label Loom holds
  for the address, and a deleted source, which `knowledge.get` no longer serves, adds
  nothing. The head is the one `knowledge.get` serves the writer: the newest under the
  namespace or its derived shadow that the writer's label scope admits, else a copy that a
  mirror the namespace marks holds and the writer's access admits
  (`document_reads.readable_heads`). So a document stored under a label passes that label
  on, and one whose label the scope does not admit adds what a missing one does. Of the
  label sets that carry items, that scope checks only those the cited heads carry in the
  derived shadow, read under any label, as a read that serves rows checks them under no
  collection limit (`namespace_labels.citing`): whether a cited row is read never depends
  on the shadow's other sets or on what the request's other reads loaded, which decide the
  bounds of a read's own check, so a row a read of the writer's own rows served is read
  here too. A cited head that a lapsed removal the writer does not hold hides is left out
  before a cited set is read by its id or an item is checked. The scope is built again
  over the sets of the cited heads it admits until those hold, so it holds what a citation
  without a hidden head holds: no set read by id, and no set with items, that only a
  hidden head carries. Under removals past `label_removals_max`, which hide a row that
  carries an entry whose namespace the writer does not hold, the scope judges the head by
  the namespaces, named by the shadow's loaded sets or the cited sets read by id, that the
  gate admits. A cited set the shadow's loaded sets lack, one stored since this process
  cached them, which the label set watermark has not dropped yet, the shadow's first among
  them, or one past the 50,000 sets one read loads, is read by its id and judged as a
  loaded one: one whose entries the writer lacks adds what a missing row does, one of no
  items whose entries it holds is read, and the items of one that carries them are loaded
  and checked. An address left out only because what its namespace withholds could not be
  read refuses the write, as an item that cannot be read does, and so does a memory or
  document read under a scope that may leave out a cited row: the namespace's label sets,
  a grant one names, an item's check or load, the removals or the gate check that holds a
  lapsed removal went unread, a cited set the loaded sets lack could not be read by its
  id, a memory whose cited head was stored again as the write read it, or more than 20,000
  heads of the cited memories in one shadow (503 `derivation_pending`). Cited sets whose
  entries the writer holds that carry items, more than 1,000 of them in one shadow or more
  than 20,000 item rows together, refuse the write 503 `label_state_unavailable`, which
  the same write meets again; a cited set the writer lacks refuses nothing. Such a refusal
  can depend on a cited head the writer may not read, one hidden under removals past
  `label_removals_max` included: the read by id of its set; a gate check of a namespace
  its set names, or the read of whom the writer reads as, that cannot verify, which
  refuses 503 `derivation_pending` even where another namespace already hides the head;
  for a set whose entries the writer holds that carries items, the set's item load and
  check and the 1,000-set and 20,000-row bounds they count toward, whose
  `label_state_unavailable` the same write meets again; and a read that the build over a
  hidden head's set repeats, which a citation without that head does not run, such as the
  incarnation reads each build makes, when it fails (503 `derivation_pending`);
- the namespaces `labels` names, with those their default labels name when the writer
  reads the namespace. One it does not read adds only itself, and no removal drops it, so
  neither a refusal nor the width says what its settings or grants hold. `labels: []`
  declares content from outside Loom.

Before any of it is read, `@me` in `labels` or `derived_from` is read as the writer's
personal collection, as the write paths read it, and refused 422 `label_alias` from a
writer that has none. A shadow name is refused 422 `label_shadow`, and a `derived_from`
item whose namespace starts with `user:`, the prefix of a person's label entry, 422
`label_person`. In a bot's `labels`, such a name declares a person entry
([person entries](#person-entries)); a person's label carries none, so in the `labels` of
a writer under the person rules it is refused 422 `label_person` too, never dropped.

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
its `user_id`, spelled as the account stores its login handle, whether or not its address
is verified, so a user erasure under that handle reaches it. Where the directory's read
of that handle ends at its bound with no handle that is the person's name, the handle may
be stored past the bound: the write is filed under no other spelling, stores nothing and
answers 503 `BACKEND_UNAVAILABLE`. A write that names another concrete user, compared in
any case, is refused 422 `person_entry_user`; an address is read as the login handle the
directory ties it to. A person entry a bot's write declares in `labels` names the person
as a reader is matched: lower-cased, with an address read as the login handle the
directory ties it to, so the row is served to that person.

A working namespace (its `working_for` names the bot, and it has a default label) is read,
for that bot, as the namespaces its default label names in place of itself: in the run's
record of a reply, and in a `derived_from` item read from it.

The removals then drop what every reader of the target reaches anyway, each kept as a
removal entry (`<entry>:<rule>`): the target itself, a person's own personal collection,
the target's default label (`default_label`), what the public reaches (`public`), and,
when the public does not reach the target, what everyone in the org reaches (`everyone`,
or `org_readable` for org-readable code).

The first refusal that applies answers, 422 `VALIDATION_FAILED` with its `reason` and the
`namespaces` it names, at most 64 of them, its message counting the rest:

| Reason                | When                                                                                                                                                                                                                                                                                                                                                                                               |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `derived_from_mirror` | The label of an op that stores no content (a copy, a source's upload) would name an access mirror, whose items each have their own readers; an op that stores content takes the items instead ([outcomes](#outcomes)), and per-item reads refuse a source's upload ([ingest writes](#ingest-writes))                                                                                               |
| `label_too_wide`      | More than `LOOM_WRITE_LABEL_MAX_NAMESPACES` (16) namespaces remain after the removals, or in the union with the version a write revises (`cause: width`), a run's record holds more reads than one label reads (`reads`), or the label names more than one person (`persons`, `limit` 1)                                                                                                           |
| `derivation_required` | A bot's write declares nothing and its runs recorded no read, or declares `labels: []` after reading other namespaces, which the body names; a personal agent's undeclared write into a target that labels people's writes (`setting: label_person_writes`); a source's upload under the person rules there whose run, a run it continues or the run it cites lost reads (`cause: run_incomplete`) |

A bot's write that declares nothing and read nothing is refused on every op, stable or
not, and stores nothing; every stored write a label was computed for answers
`label_checked: true`. Each such refusal of a write is counted
(`loom.write.derivation_missing{op, outcome}`, outcome `refused`); a dry run's is not, as
it would store nothing. The call's ledger row names the writer rule and kind that refused
it. Every stable op that labels what it stores is at contract 2, the contract
that refuses such a write ([stable contracts](../reference/operations.md#stable-contracts)).
A record, label state, grant or item that cannot be read refuses the write 503
`BACKEND_UNAVAILABLE` with reason `derivation_pending`, retryable after 5 seconds. A
person's run that lost reads, or that continues or cites a run that did, refuses it with
the same reason, but only a new run that neither continues nor cites such a run passes
it: it sends no `Retry-After` and is classed `configuration`, so no SDK resends it. A
source's upload is refused 422 `derivation_required` with `cause: run_incomplete` for it
instead, so its worker counts that one document failed and goes on.

For a bot, the label reads one statement for each level of its run's chain and one for its
token run, without incomplete markers, and the run's begin row, which names its family,
once per process (`run_reads.family_of_run`, kept five minutes). A write that cites a run
(`derived_from_run`) reads that run's begin row the same way and, when another bot began
it, that bot's row, never from a cache (`run_reads.companion_of`). A person's write into a
target that labels people's writes also reads its run's incomplete markers
(`run_reads.marked_reads`), since a run that lost reads refuses it. The heads of the items
of each namespace the write cites are read together, eight namespaces at a time, as
decision statements. Each cited namespace's memories take two reads more, of the key,
version and label columns of the cited heads in its derived shadow under any label, at
most 20,000 rows each, one before the heads and one after them: a head the second finds
that the first did not, one stored meanwhile, may carry a set the scope did not check, so
it refuses the write. Its documents take one read of the shadow's heads, without their
text, and the scope judges those same heads. When heads are cited, a scope over no cited
set comes first: it reads the shadow's loaded sets and checks their entries at the gate,
but reads no cited set by its id and checks no item, and it leaves out the heads a lapsed
removal the writer does not hold hides. A cited set the shadow's loaded sets lack then
takes one read by id, and the scope the heads are read under checks the items of the cited
sets alone. Those reads and those checks run as private work, with memos of their own for
their scopes, gate checks and item loads, counted in no `ch` or `pg` part of
`Server-Timing` or of the request's ledger row. The reads of the cited heads' columns run
as private work inside a request, sending the op as their `log_comment`
(`ch.uncounted_in_request`), and are counted outside one, in a worker pass or the CLI.
They note nothing as served, no namespace its audience cut and no check a repeat of the
call must pass, and they read copies of the request's memos (`request_work.memos_apart`),
of those binding its principal binds, such as a delegated token's creator grants and its
caller's reach of each label namespace (`context.request_memos_apart`), and of the login
handles its reach reads, so no later read of the request takes an answer they read, and a
hidden row there changes no count or note the writer is served. The scope is then built
again over the sets of the cited heads it admits, which checks their items again, until
those are the sets it was built over: at most one build more while the removals are read,
and, under removals past `label_removals_max`, where the namespaces the sets read name
decide which heads' removals the writer holds, at most one more for each cited set. So the
last scope holds what a citation without a hidden head holds: no set read by id, and no
set with items, that only a hidden head carries. Only the grants that admit the last
build's checks leave their `namespace.platform_access` rows, with those of the first
scope, whose checks every build makes (`namespace_labels.citing`): a hidden cited row
leaves none. The sets the last scope lets in are noted for the request as a read under it
notes them. The incarnations of the namespaces `labels` declares and of the cited items'
namespaces are read in one statement, and one more only when a default label names a
namespace outside them. The target's default label, whether it labels people's writes, and
the grants to everyone in the org come from the org's cached values.

A write whose label is empty is stored in its target, with the label's removals in
`reach_removed`. The audit row of a stored write (`memory.set`'s receipt, and one
`knowledge.upsert` row per stored upsert) carries the writer rule and kind,
`label_checked`, the declaration (`external` for content from outside Loom, `complete` for
one built from its declarations alone) and the cited run, with `token_run_excluded`,
`excluded_reads`, a public client's bot (`act`) and the `derived_from` references the
write sent (`@me` read as the namespace) when there are any, never content. A reference to
a document (`knowledge:`) names it by its address, a per-item item's among them, which can
end in an upstream title's words, a person's name among them, while the audit log outlives
the item and every erasure. So the row of a write whose label carries per-item items, as a
write's does whose own read resolves a citation to a per-item item, keeps its memory keys
and no document reference (`labels.audited_refs`), at the top level and in each entry of a
bulk write's `labels`: the label does not say which reference reached which item. The row
of any other write keeps every reference it sent, which the cited items of [labelled
outputs](#labelled-outputs) are read from. A citation the write's read does not resolve
(an item whose list no longer admits the writer, or a read under an audience other than a
bot's bound group audience, which reads no mirror) adds no item, as a missing document
adds none, and stays unless another read of the write puts an item on the label. No row
keeps a `source_resource_id` that cites a document (`knowledge:`), as `decision.record`
and `memory.move` take it and the decision miner writes it (`audit_label.stored_subject`).
A namespace snapshot's audit tail serves no document reference of either field
(`audit_label.without_items`), for a row of any write and any build. An op that names a
document by its address in an input field (`source_uri`, `source_uris`) keeps the address
as sent, as an input subject keeps every naming field (`audit.input_subject`). `loom
doctor --rollback-to` reads the writer rule of these rows, those of the bulk ops and of
source uploads included, to find the bots that wrote.

### Each entry of a bulk write

`memory.bulk_set`, `memory.import` and `knowledge.bulk_add` take `derived_from`,
`derived_from_run`, `labels` and `derived_from_complete` on each entry, and compute every
entry's label before anything is written (`bulk_labels.write_labelled`,
`writes.handle_knowledge_bulk_add_op`). The run evidence is read once per call: inside
`labels.one_call`, the request run's record, the token run's, a cited run's, each
`derived_from` item and whether the target labels people's writes are each read once (a
cited run's record once per call, refused 422 `derivation_unknown` or not), and each entry
adds the items it cites and its declarations. Each entry's label also keeps the
label of the version it replaces when the writer is served that version: a memory key's
versions under the target and its shadow are read for every key at once
(`labels.key_pairs`), a document's for every address at once
(`source_claims.served_documents`), each with its version and label columns alone.
`LOOM_WRITE_LABEL_MAX_NAMESPACES` bounds each entry's label. There is no call-level
declaration: each entry sends its own.

- **Refused alone.** An entry whose label a write of it alone would refuse is answered
  with that refusal's reason and is not written; the other entries are. `memory.bulk_set`
  answers it as the entry's `conflict_verdict` with `version: 0` and the refusal's text
  in `next`, `memory.import` as a `refused` result with the reason and that text in
  `message`, and `knowledge.bulk_add` as a `refused` outcome with the code, reason and
  message. Over MCP that text and message, and those of a refused write alone (below),
  are the refusal's MCP text. A record or label state that cannot be read refuses the
  whole call 503 `derivation_pending` before any entry is written.
- **Written apart.** In `memory.bulk_set` and `memory.import`, an entry whose label names
  no namespace and drops none, over a key with no version in the shadow and none hidden
  from the writer, is written with the rest by the batch path, which reads a key's
  versions with no label scope. In `knowledge.bulk_add` the label alone decides, so such
  an entry is written by the batch path whatever its address holds under the shadow. A
  document there stays live beside the one written, and a reader admitted to both is
  served the newer. The batch path decides over the head under the target as the writer
  is served it, before its claims and under them, as a single write does ([one current
  version per key](#one-current-version-per-key)): a head under a removal the writer does
  not hold is written over as none. Any other entry, and every entry of its key, is
  written alone, as a single write stores a labelled one: its label stored first, then
  the row in the target's shadow (or the target, for a label that only drops
  namespaces), over the one current version of its key, with the same checks. The batch
  path has no shadow, so this keeps one way of storing a labelled row.
  The entries of one key are written one after another in request order, and four keys
  at once (`labels.ALONE_AT_ONCE`), once the batch has stored its entries: an entry's
  checks see what the batch stored and what the call's writes alone of other keys stored
  before it, in no fixed order across keys. Each such entry costs a single write, so a
  call writes the first 200 of them, and answers each one past them, and every later
  entry of its key, `labelled_entries_over_limit` on its own result, which another call
  writes.
  The bound is the most sets the Python SDK coalesces into one `memory.bulk_set`, so no
  coalesced burst meets it, and `memory.import` takes no more entries than that. A memory
  entry written alone stores no extraction-only field (`topics`, `concepts`, `derived`,
  `question_topic`, `temporal_anchor`, `temporal_confidence`), and runs neither of the
  call's `contextualize` and value-update detection (`detect_updates`, or
  `LOOM_MEMORY_EXTRACT_VALUE_UPDATES` when the call leaves it unset): its result's `next`
  names each such field it set off its default and each option the batch would have run.
  It is answered as the batch answers an entry: a merge with `version: 0` and no
  `memory_id`, a dry run with a version above 0, a dry run over a pinned key or a pinned
  peer as the refusal of the write (below), and a merge on a call that reinforces nothing
  (`memory.import`) reinforces no row.
- **Its write refused.** A 4xx of an entry's write alone is answered on the entry: a code
  the batch answers per entry as the batch answers it, listed where the batch lists it
  (`skipped_pinned`, `rejected_pinned`, `skipped_protected`, `skipped_locked`,
  `skipped_blacklisted`, `skipped_checks_required`, `skipped_review_required`), any other
  on `memory.bulk_set` as `write_refused` with the code in `next`, on `memory.import` as
  a `refused` result with reason `write_refused` and the code in `message`, and on
  `knowledge.bulk_add` as a `refused` outcome with its code and message. An entry body
  the single write rejects answers the same way, naming the field. A stored entry is
  listed as the batch lists its verdict (`proposed`, `merged`, `duplicates`,
  `conflicted`, `retyped`), the list then in request order, each key placed by its first
  entry in the request; `knowledge.bulk_add` lists every `skipped_checks_required` entry
  in request order. A 5xx fails the call once the batch and every other key's writes
  alone have ended, the later entries of its key unwritten; a retry runs the call again
  ([what it restates](storage-authority.md#publication)). A `memory.bulk_set` call with
  an idempotency key under the Postgres authority is the exception once it has committed
  a row, since a retry under that key answers what was committed and writes nothing: it
  answers an entry that failed before its commit, and the later ones of its key, as
  `write_refused`, with the code of the 5xx in `next`, to be sent again under another
  key, and one whose commit's answer was lost as `write_refused` too, with `next` saying
  that it may be stored. A write alone that is committed but not yet published stops no
  other entry: the call answers its `PUBLICATION_PENDING` once all are written, with the
  entries refused in `refused_entries`
  ([the write path](storage-authority.md#publication)).
- **Answered.** Each result carries `label_checked` and `input_namespaces`, empty where
  the entry stored no row, and each op answers `labels_applied`, how many entries sent
  `labels` and had their label computed from them (an entry then refused for its write or
  past the bound included; on `memory.import`, the first entry of each text alone, and on
  its dry run too), which `APPLIED_FIELDS` names as the proof of each entry's `labels`,
  `derived_from_run` and `derived_from_complete`, and of a memory entry's `derived_from`:
  a server a release behind drops them unnamed and answers none. `knowledge.bulk_add`'s
  `sources_linked`, `replaces_linked` and `unchanged` count the entries written alone too.
- **Audited.** An entry written alone leaves the audit row its single write leaves, under
  the call's op (`memory.bulk_set`, `memory.import`, `knowledge.bulk_add`).
  `memory.bulk_set`'s one row for the batch (`memory.import`'s batch is written through
  it) names the call's writer rule and kind and a public client's bot, the token run's
  `token_run_excluded` once when every stored entry has the same, and, by key, the other
  label fields of each stored entry whose label it declared or that cites a run or items
  (`labels.bulk_audit_fields`). `knowledge.bulk_add`'s batch leaves one row too, with
  the addresses and revisions of the documents it stored or held as drafts and the same
  label fields by address.
- **Coalesced sets.** The Python SDK sends a burst of `memory.set` calls as one
  `memory.bulk_set`. A coalesced set whose entry wrote nothing under a verdict the SDK
  neither raises nor answers from the row (a refusal for its label, `write_refused`,
  `labelled_entries_over_limit`) goes out again as a `memory.set` of its own, in order,
  and its caller gets that answer. A Python SDK a release behind reads such a row as a
  write that changed nothing, with no error, so a bot whose sets may be refused for their
  label or by their write alone needs this release's SDK, or `coalesce_sets=False`, to
  see those refusals.
- **Undeclared.** A bot's entry that declares nothing after its runs read nothing is
  refused `derivation_required` on its own result, as a `memory.set` is: `memory.bulk_set`
  answers it in `conflict_verdict`, `knowledge.bulk_add` as outcome `refused`.

An import's re-run compares each key with the version the writer is served under the
target and its shadow, so an entry an earlier run stored apart is left as it is, and no
entry is skipped against a version the writer may not read. Each head is judged with its
writer, as the batch's own read of the keys judges it (`labels.key_pairs`), so the
writer's own row of a set it reads on its own rows alone (`LabelScope.own_only`, or a set
that carries items under per-item `own`) is the version its entry is compared with, and
another writer's row of that set is never compared, nor a version an open publication
request lets in.

### Ingest writes

An op marked `ingest` stores content an upstream carries in:
`knowledge.source.worker.put` and `knowledge.source.worker.put_batch` store a source's
copies. An item that sends `labels` or `derived_from_run` is labelled from them, as any
write is; one that sends neither declares an implicit `labels: []`
(`Declared.implicit_empty`). The implicit declaration
stands only when neither the request run nor the token run recorded a read; otherwise
those reads label the item. When it stands, the label's declaration is `implicit`, which
`loom.write.label_declared_empty{declaration="implicit"}` counts once the copy is stored.
An upload is labelled only where its copy is about to be written, so one answered
`unchanged` or `over_cap` reads no run record, and one whose write is then refused
(`over_budget`, a required suite) counts no declaration and stores no removal entry: its
label's are stored once the write is judged and prepared, and a `put_batch` entry's right
before the batch's bulk write, past its page fetches and embedding call. Whether a
mirror's upload stores a copy depends on the copy the mirror holds, so its count is
private work, which the mirror's scope keeps from every public metric to the end of the
request. The token run's
record is read for each copy written, never kept across uploads: a read recorded between
two uploads labels the later one. A put of an original that asks for its bytes computes
the label first, so a declaration the put would refuse is refused before the upload. An
audio or video original's copy is written by its transcription job, with no request to
label from: the put that queues the job computes the label and the job holds it
(`LabelSet.to_json`), and its write stores that label, its entries first, and counts and
audits it as a put's stored copy.

A table or push source whose card says `derived` (`loom.knowledge_source_cards.derived`,
set with `derived` on `knowledge.source.worker_assign` or `--derived true` in the CLI)
carries content built from Loom reads: its items take no implicit declaration, and one
that sends neither `labels` nor `derived_from_run` is refused 422 `VALIDATION_FAILED`,
reason `derivation_required`, `cause: derived_source` (`labels.source_entry_declaration`,
given the flag `source_push_turns.source_derived` reads once per put or put_batch); the
turn goes on. A copy is labelled from its upload alone, never
unioned with the copy it replaces, since it holds the upstream's text. A copy is stored,
listed, counted and retired in the source's home alone, so a copy whose label names a
namespace is refused: 422 `label_too_wide` with `cause: source_copy` and `limit: 0` on a
namespace source, and on a mirror, whose copies are read through their own access lists,
422 `derived_from_mirror` for a label that names or drops a namespace. A copy carries no
item either, so an upload that per-item reads attribute is refused 422
`derived_from_mirror` on every source (`labels.COPY_FROM_ITEMS_TEXT`), the message
pointing at `knowledge.upsert`, which stores such content in the derived shadow for the
readers its items admit. The label reads them as a content write does, under the writer's
run, MCP session run, token run, writer identity and cited run, with their markers; a
mirror's documents served through a labelled row leave the row's items in the record and
no entry of the mirror, so only those items say what the upload drew on. Item reads that
a run, a run it continues, the cited run or the MCP session's run lost, which hold a
content write for good, refuse the upload 422 `derived_from_mirror`
(`labels.COPY_ITEMS_LOST_TEXT`): no resend of that document passes, so the worker counts
it failed and its turn goes on. Its `next_step` is to upload from a new run that neither
continues nor cites such a run (`labels.UPLOAD_RUN_LOST_NEXT_STEP`), in place of the
reason's step, since a `knowledge.upsert` from the same run is held too. An upload under
the person rules, which a service account's token that names a person credential kind
makes, into a target that labels people's writes, whose run, a run it continues or the
run it cites lost reads, is refused the same way, as that one document: 422
`derivation_required` with `cause: run_incomplete` (`labels.COPY_RUN_LOST_TEXT`) and the
same `next_step`, where a content write is held 503. Lost item reads of the writer
identity hold every upload of that writer 503 `derivation_pending`, retryable after the
time until they leave `labels_token_run_window_s`, as they hold its content writes. Each
copy a put stores leaves one audit row with the label's fields, the implicit
declaration's included, and the sha256 of the copy's address, never the address. A `put_batch` call
leaves one audit row for the call: the source, the number of copies it stored, the
writer rule, and, by the sha256 of each address, the label fields of each of the first
200 stored copies whose label is not computed from the writer's reads alone
(`labels.bulk_audit_fields`).

### Typed records

`memory.record.write` computes its write's label in its wire handler, before any lock
(`records._write_label`), as `memory.set` computes one: from the request's run, its
token's run, the run it cites (`derived_from_run`) and the namespaces it declares
(`labels`, `[]` for content from outside Loom), under the same writer rules, so a bot's
write that declares nothing after reading nothing is refused 422 `derivation_required`.
It takes no `derived_from` and reads no per-item reads into the label. A record is stored
in its namespace, never in a derived shadow, and every reader of the namespace is served
it, so the write stores only what such a record can carry:

- Text per-item reads attribute is refused 422 `derived_from_mirror`, as a decision's is
  ([decisions](#decisions-and-user-corrections)), with a message of its own
  (`records.RECORD_FROM_ITEMS_TEXT`).
- A label that names a namespace or a person is refused 422 `label_too_wide` with
  `cause: record` and `limit: 0`, naming them (`labels.not_carried`). Only a row of the
  derived shadow carries such a label; the message points at `memory.set`, which stores
  the content there for the readers its label admits.
- A decision's or another kind's row, which its record op writes beside the record, is
  stored in the namespace too, since a redaction pairs a record with the namespace's
  versions of its key alone. A write of one whose label, joined with that of the version
  of the key it is served, is stored apart (`memory.set`, `memory.pin`, a labelled
  `memory.bulk_set`, `memory.import` or `memory.set_from_messages` entry written alone, the
  kind and decision ops, an accepted user correction, a curated document's import,
  `memory.move`, a correction plan's item, a kept row's disclosure copy, each setting
  `MemorySetInput._kind_row`, judged by the type a classify hook gives) is refused 422
  `label_too_wide` with `cause: record` and `limit: 0`, naming the label's namespaces
  (`write._set_fetch_existing`). So is one a held restatement makes a kind's row by keeping
  the held head's type (`_as_held`), a move's included, judged again by its final type and
  tags, and a revision, a `memory.amend` or a restore of one stored in the shadow, a
  `decision.review` correction or accept included, naming none
  (`labels.refuse_kind_row_in_shadow`); nothing is stored. A write of any other row
  through those ops, a fact sent with no kind's type or `decision` tag included, is
  refused the same, naming the label's namespaces, when its label stored apart would
  supersede such a row of the namespace at its key (`labels.retires_kind_row`): that
  row's record would stay paired with a version no reader is served. A kept row
  supersedes none. Only a version the caller reads is judged, so the refusal says nothing
  of one it does not read: such a row, one that carries a removal the caller does not
  hold, is superseded by the write as any version under the other name is, and its record
  stays paired with the tombstoned version. A copy keeps its source's type
  and tags, so a copy of such a row (`memory.copy_to`, `memory.cross_promote`,
  a copy rule's run) whose own label names a namespace or a person is refused too, naming
  them (`labels.label_for_copy`). It is judged by the source row the caller is served and
  the label the copy computes, before the destination is read, so the refusal says nothing
  of what the destination holds; a copy rule's run reports the row `refused` with
  `kind_row_apart` ([copy rules](./copy-rules.md#refusals-and-failures)). A copy by
  `memory.copy_to` or `memory.cross_promote` of any row whose label stores it apart is
  refused the same when it would supersede such a row the caller reads at its
  `target_key` (`labels.KIND_COPY_OVER_TEXT`); a copy rule's run writes over no live row
  at the key but its own earlier copy (`collision`). A
  `namespace.restore` leaves out each kind's row of its payload whose planned label stores
  it apart, counts it in `skipped_kind_row_apart` (`labels.kind_row_apart`), and restores
  the rest. A correction plan's item and a disclosure write under their row's type and
  tags: the plan's check refuses the plan, and its accept records the item `refused`
  ([corrections](corrections.md#checks-at-submission)); the disclosure's preview and confirm
  are refused, a kept row's copy and a labelled row rewritten in place alike, and so is a
  request for a kept row's publication ([disclosure](#disclosure)). Which applies turns on
  whether the caller reads the row. A write the caller makes to publish a row it reads (a
  share, a disclosure, a request for its publication) is refused, since the refusal tells it
  nothing it does not read. A maintenance write and `governance.declassify`, whose caller
  may not read the row, rewrite it in place with its text unchanged: a touch, a verify, an
  unpin, an item re-point (`labels._repoint_rows`), and a declassification that leaves a
  namespace in such a row's label ([declassify](#declassify)), where a refusal would tell
  its caller the type of a row it may not read. A curator draft's promotion and rewrite
  write a `semantic` row only where the reviewer is served no live row, so they store no
  kind's row. `memory.consolidate` stores a summary under its last member's type and its
  members' tags, in the shadow when a member is labelled: it judges no kind's row, so it
  can store one there, as a previous build's `memory.move` did, under the source's type or
  the one the call named. Such a row pairs with no record, and the key's records
  stay paired with its versions under the target, so a redaction of the target version a
  record was written with purges the record even while the row in the shadow states its
  text.
- The removal entries of the namespaces every reader of the target reaches anyway (its
  default label, what the public or the whole org reaches) are stored in the target's
  summary first (`labels.record_write`) and carried by the record and its field rows.
  Under the ClickHouse authority the record carries them beside those of its writer's
  memory row at the key (`records._writer_removals`), and a record whose fold keeps
  values of the record it supersedes (a field it left empty, a list it unions) carries
  that record's removals too, as a revision keeps the label of the version it replaces.
  Under the Postgres authority every read of a head judges it by its writer's memory row
  at the key, and the record relabel and `loom reconcile` send a head again with that
  row's label, so a removal the row does not carry would not stay with the record: the
  write is refused in its transaction, 422 `label_too_wide` with `cause: record`, naming
  the namespaces of those removals (`records._refuse_unheld_removals`).

The answer carries `label_checked` and an empty `input_namespaces`. The op's audit row
keeps the label's fields (`labels.audit_fields`: the writer rule and kind, the run it
cites, the namespaces only a bot's token run read under `token_run_excluded`) and the
label of the record it stored (`audit_label.subject_field`), so a reader that label leaves
out is not served the row, and the record's removals are noted for the request's other
audit rows and its ledger row (`audit_label.note`). A stored write is counted by what its
label rests on (`labels.count_stored`). The record a `memory.set_from_messages`
extraction projects is written in process with no label of its own, as that op stores its
memories ([derivation census](#derivation-census)).

### Revisions

`memory.update_by_id`, `memory.update` and `memory.amend` write the caller's text over a
stored row in place: the revision keeps the row's name, `user_id` and memory id, and an
amend's correction of a past span is written beside the row's head. A revision of a row of
the target whose label only the derived shadow carries is `memory.set`'s write there,
under the same memory id, or an amend's refusal (below). A revision that sends content
(`value`, `tags`, `concepts`, `entities`, `entity_types` or `relations`; every amend)
computes the writer's label in its wire handler, before any lock, as `memory.set` computes
a write's (`write.revision_label`): from the request's run, its token's run and the
per-item reads that attribute it, under the same writer rules. A keyed `memory.update` or
`memory.update_by_id` computes it only once its resend found no revision its key recorded,
so a resend is answered `idempotent_replay: committed` whatever its runs read since. The
ops take no declaration, so a revision stands on an implicit `labels: []` when no run of
the request recorded a read: a bot that read nothing is not refused `derivation_required`,
and its text takes the row's label alone. It is refused as `memory.set` is, 503
`derivation_pending` when a run record, a grant or the label state cannot be read, and 422
`label_too_wide` or `per_item_label_over_limit`. A revision that sends no content (a
`char_limit`, a revival) reads no run and keeps the row's label.

An accepted change request (`memory.change_request_decide`) writes the text an agent asked
for as the accepting person's revision, labelled as their `memory.update_by_id` of that
text (`update.revise_fetched_row`): their label is joined with the row's as below, and the
accept is refused, and counted under its own op, as `memory.update_by_id` is. Over a row
of the target whose joined label only the derived shadow carries, it is `memory.set`'s
write there under the row's memory id, held to the version the person read: a write or
delete since, of the tags or the pin alone included, refuses it 503
(`write._refuse_moved_revision`), which the accept answers as `MEMORY_MOVED` with the
memory as it is now, or not found for a memory deleted since; a 503 over the version they
read is passed on, for a resend to read again. The text carries what the asking agent
read too: `memory.suggest_change` stores with each ask the label the agent's own
`memory.update_by_id` of the memory would take (`write.revision_label`), refused as that
write is and stored before the ask as a write stores its label, and the accept joins the
label of the last ask, whose text it writes, as a row the text was drawn from. An ask
stored by a build that records no label is refused 422 `label_not_recorded`, and the
agent asks again. A reader is shown a change, its count and its history, in
`memory.change_requests`, `namespace.worklist`, a decision and a refusal's advice, only
when their label scope admits every ask's label as it admits a row of that label in the
memory's namespace; any other reader is answered as for a change that nobody asked for.
So is the limit on open changes a new ask meets: it counts those the caller is shown. The
open changes are read 5,000 a read, the last asked first, and while one comes back full
the next reads those below its last. A read judges each ask's label by the condition every
label-scoped read applies (`label_scope.namespaces_sql`), over the ask's label columns
under the name a row of its label is stored under, so a change with an ask the caller is
not served takes no place in it; each change it reads is judged again
(`label_scope.admits`), and one the read let in and the scope does not admit is left out.
What a read reads still grows with the changes it groups, those the caller is not shown
among them, and so does the number of its statements: it cuts the namespace's change rows
by (memory id, fingerprint) into ranges of about 200,000 rows
(`store.change_requests.OPEN_READ_SLICE`), so a change's rows fall in one range and a
memory's changes in several, groups each in a statement of its own with no FINAL, each
row at its newest version by `argMax` of the version, and reads whole only the changes it
keeps, 50,000 of their rows a statement, each row's key at its newest version read first
(`store.change_requests._open_sql`). The answer leaves out the store figures of all of
them. A change stores at most 1,000 asks of a read scope, up to 1,000 more with each move
of the decision between two stores, and one a principal past them
(`change_requests.MAX_ASKS`), so a statement holds a bounded share of rows: at most 69 MiB
over 50,000 to 1,000,000 change rows, of changes asked once or 1,000 times, in 300 to 900
parts, where a FINAL statement of the whole namespace, which holds a block of each part
it merges, held 85 MiB over 25 parts and up to 847 MiB over 310, and one statement reading
1,000 changes of 1,000 asks whole 419 MiB. So the 256 MiB ceiling past which a statement
is refused (`open_changes_past_ceiling`) catches a fault, or one change of more than
about a million rows, which the bound on asks keeps a change from reaching. The
list, the limit and a decision judge every ask's label, one under another copy of the
memory than the caller's read scope keeps too, and count, date and show a change by its
asks in that scope, so a change asked only of another copy answers as one nobody asked
for. An
ask whose label the agent's own label scope does not admit, as after a grant removed since
its run read, is refused 422 `label_too_wide` with cause `unheld`, `limit` 0 and no
namespace: its own list would not show it. That check judges the ask's label as a write
judges a row it cites (`namespace_labels.citing`), by a scope built apart from the
request's, which was built before the ask's set was stored: a set this replica's copy of
the shadow's sets lacks, one another replica stored, is read by its id. Where that read,
a grant the set names or its items could not be read, or its items are past one check's
bound, the ask is refused 503 `label_state_unavailable`, which names no lost grant.
`memory.apply_everywhere`, its undo included, writes the row's tags less or
plus its scope and adds no text of its own: as `memory.lock` does, it keeps the row's
label where the row is stored and reads no run. The decision miner's tag writes (a
`source-changed` flag, the repository's tag, a rolling copy's window tag) are revisions
the server makes for no request: they read no run of a request the miner runs in, and
carry the label the miner derives for the rows it writes (`labels.derive_label`): the
document's, which the tags are drawn from, joined for a candidate's row with that of the
decisions its placement showed the model, as the miner's `decision.record` of the row
carries it. That label is joined with the row's as below, so a tag write narrows the row's
readers by a removal the document passes on and never widens them; a document that drops
nothing leaves the row's label as it is, and a label the row cannot carry refuses the
write, which the run reports, with nothing written.

The writer's label is joined with the label of the head the version is written over
(`write.revised_label`): the head a conditional revision re-reads under the key's lock,
else the head its handler read. The join holds for the head the version lands over, since
the insert refuses a head that moved since it was read (`expected_heads`, under Postgres
`heads_unchanged`), 503 with nothing written:

- A label that adds no entry, removal or item leaves the row's label as it is, the common
  case of a writer that read nothing beyond the row's readers.
- Otherwise the row's label with the writer's joined, settled again over both labels' items
  for the outcome the row holds (kept when its label holds a kept entry, labelled
  otherwise), is stored in place of the row's, its label set, item set and removal entries
  stored right before the row (`labels.record_write`) under either authority, and held to
  the width of the row's label as `memory.set` holds a revision. A new text is judged
  beside the pinned rows of that label's set (`pin_guard.refuse_new_text`), not the
  row's.
- A revision never moves its row to the other side of its key. It follows a move's rule
  (`labels.same_readers`), which compares the user the row is filed under and its kept
  entries, a person's or a writer identity's: they decide whether the row is kept for
  someone or is the version every other reader reads. A joined label whose kept entries
  differ from the row's, or whose person entry files the row under another user, is
  refused 422 `renamed_readers` (`write.REVISION_OUTCOME_TEXT`) with nothing stored, and a
  person entry that names another user than a named row's is refused 422
  `person_entry_user` in a revision's words (`write.REVISION_PERSON_ENTRY_USER_TEXT`),
  which point at `memory.set`, since `memory.update_by_id` and `memory.amend` take no
  `user_id`. The joined namespace entries, the items and a person entry
  (`user:<person>/<family>`) are not compared: they only narrow who among the row's
  readers is served it, as any label does. So a bot reading for x revises x's own row of
  the derived shadow in place, the entry joined, and readers other than x and x's bots are
  no longer served it. A shared row a bot revises while reading for one person would be
  filed under that person, and one withheld for the bot past `write_label_max_items` would
  become one writer's, in place of the version every other reader reads. The message
  points at `memory.set`, which stores such text beside that version.
- A kind row of the namespace itself (a decision, requirement, hypothesis or experiment,
  or a row tagged `decision`) keeps its record only beside a row of that namespace, so a
  revision of one, or one whose tags make its row a decision (`write.revises_kind_row`),
  whose label only the derived shadow carries is refused 422 `label_too_wide` with limit
  0 and `cause: record`, in a kind row's words: the message names the namespaces and
  people the label names (`write.REVISION_KIND_LABEL_TEXT`), or, for a label that names
  none and rests on per-item reads alone, says the revision draws on restricted documents
  and names none of them (`write.REVISION_KIND_FROM_ITEMS_TEXT`).
- Over any other row of the target itself, such a label cannot be stored in place
  (`write.StoredApart`). `memory.update` and `memory.update_by_id` hand the revision to
  `memory.set` (`update._revise_apart`) once the revision's own checks passed over the
  head (its value lock, `revive` for an expired row, `if_match_sha256`) and the rule above
  held, outside the key's lock. `memory.set` takes that lock and holds the write to the
  version the revision read, from which the fields the revision did not send come: it
  checks `if_match_sha256` again over the version it is served and, before the guards that
  read the served version, refuses 503 `ADMISSION_CONTENDED` with nothing stored when that
  version is another one, written or deleted by another request since the revision's read,
  one of the tags or a pin alone included (`write._refuse_moved_revision`). A delete, an
  unconditional revision and a plain `memory.set` other than a decision's take no key lock,
  and under Postgres the lock is per process, so the commit holds the write to the very
  heads it read under both names, as a conditional write's does
  (`MemorySetInput.held_to_read`): under Postgres the head recheck compares them whole, on
  ClickHouse the write fence checks them before the insert (`set_commit._insert_version`),
  and one that moved starts the write over from its read, which refuses it when the
  version the revision read moved; a change under the shadow name alone lands on the next
  pass. On ClickHouse the fence lifts the version
  above a delete under the shadow name that committed above the version it drew, for a
  revision sent with `if_match_sha256` too, whose check read the row of the target
  (`set_commit._lift_before_insert`). `memory.set` stores the revised row in the derived
  shadow under the row's memory id and supersedes the row of the target
  (`labels.SUPERSEDED_TRACE`), as it does for the same text by the same writer: the search
  documents, the conflict, refused-value and blacklist checks, the audit row (under the
  revision's op), the webhook event and the Postgres commit are `memory.set`'s. So is the
  request's idempotency key: the version records it as the revision's own does
  (`client_op_id`), so a resend under ClickHouse answers that version, and under Postgres
  the commit marks the key committed. A `memory.update_by_id` answer rebuilt from that
  commit names the target as the namespace that holds the row, the one its handler admits
  the caller on, so a caller who holds the op's role there is served it
  (`idempotency._committed_hit`). The fields keep a revision's meaning
  (`update._apart_input`, `MemorySetInput._revises`): the tags, concepts, entities,
  confidence, run and evidence class the revision gives, `char_limit` as sent (none drops
  the cap), the row's expiry kept, none included, so neither the type's retention nor a
  sensitive row's retention window starts, unless `revive` clears it, and a restatement of
  another row stored as that row's duplicate rather than merged into it, except one that
  keeps the text of a row a person stands behind, which only a person retires: it lands
  `clear`, as a revision in place does (`protection.undemoted`). The columns
  `memory.set` would derive for a new text are the ones a revision in place stores
  (`update._apart_columns`): the row's source class, so an extracted or observed row is
  not stored as the reviser's assertion, its reinforcement count and times, grade,
  evidence and files, the entities the revision gives, with the "names none" mark for
  `entities: []`, and the cleared grade, evidence and source of a `cited` row whose value
  is saved. The protected-attribute tags `memory.set` adds from the text are its own. The
  label is settled at the row's key as `memory.set` settles a write's, so beside another
  version of the key under the row's identity in the shadow the revision is refused as
  `memory.set` is: 422 `kept_beside_shared`, or `row_key_held` when the caller does not
  read that version ([one row key](#kept-versions-and-sharing)). Publication is left to
  the commit check (`review_policy.require_publication`), as a revision's is: under a
  review rule new text is refused there rather than held as a proposal the answer cannot
  name. The answer is the revision's (`update._apart_answer`); `memory.update_by_id`'s
  carries `withheld` when per-item reads attributed the version. `memory.amend` refuses
  such a correction, 422 `amend_stored_apart` (`amend.refused_apart`): a corrected past
  span under the other name means nothing, since the head's text does not change, and
  `memory.update` stores the version instead. One drawn from per-item reads is counted as
  a refused write drawn from a mirror.

The revision's audit row keeps the label's fields (`labels.audit_fields`), and a stored
revision is counted by what its label rests on under its own op (`labels.count_stored`),
by `memory.set` for one it wrote. A revision that sends content adds the reads of its
label computation, the same reads `memory.set` makes, and one that stores a joined label
adds the waited inserts of its label state; the join reads only the head the revision was
authorized on, so neither reads a row the caller does not read. One handed to
`memory.set` sends, after its head read and label computation, the statements a
`memory.set` of the same text held to the version it read sends, the key's write lock
included. Its settle reads the key's versions under both names as any `memory.set` by the
caller does: a version there the caller does not read decides only the `row_key_held`
refusal, the one-row-key exception.

### Evidence imports

`memory.import_evidence` stores the raw chunks of a bundle `memory.export_evidence` served.
The export serves a labelled chunk to a reader its label admits and notes the chunk in the
run's record, and the bundle names no label. So the import labels its chunks from that
record (`evidence_transfer._chunk_label`), once per call, before the blacklist reads a
chunk and before any chunk is embedded or written. It takes no `labels`: its label is
computed as an ingest write's implicit `labels: []` is ([ingest writes](#ingest-writes)),
under the [writer rules](#writer-rules). The reads of the request's run and the runs it
continues, or of a bot's token run, label the chunks; a person's run labels them only in a
target that labels people's writes; and a call whose runs read nothing stores them as
content from outside Loom, so a bot's import of a bundle file is not refused
`derivation_required`. A chunk a run exported from a restricted namespace and imports
again is stored for that namespace's readers alone:

- A label that names a namespace or a person stores the chunks in the target's derived
  shadow with its `label_set_id` (`labels.store_namespace`), and a removal rides them in
  the target in `reach_removed`. The label set and removal entries are stored first
  (`labels.record_write`), and each labelled chunk is noted for the request's audit and
  ledger rows before it is sent (`audit_label.note`). A chunk's links to memory keys are
  stored under the chunk's own name, the shadow for a labelled one, with the chunk's hash,
  and an export reads a served chunk's links under the name the chunk is stored in
  (`chunk_links.chunk_memory_keys`). The link table's sort key holds the hash only for a
  bound importer, so the link of a chunk with no user names its chunk in place of a turn
  (`chunk_links.chunk_link_id`), and FINAL keeps each chunk's links apart. A chunk with no
  user is named and held back by the links of each chunk with no user the caller admits at
  its session and index, its own among them (`evidence_transfer._links_of`): a key an
  edited re-import's newer copy shares still names and holds the older copy, and a chunk
  the caller does not admit takes no key off one it admits and adds none. In the target,
  the links there that name no chunk count too: an older build wrote an import's links so,
  and a capture writes one for a chunk that copies no turn. Each carries the hash of its
  last writer alone, and only writes with no label columns store such links in the target.
  The same text imported with a label and without one is stored twice at one session,
  index, importer and hash, once in the shadow and once in the target: an export pages
  chunks by those four and whether the chunk is stored in the shadow
  (`chunk_links.ChunkAddress`), so a page that ends on one copy leaves the other to the
  next, and its cursor does not name the shadow.
- A chunk stored in the shadow is checked against the refusals of the shadow and of the
  target, as every write is ([erasure](#erasure)), before the embedder and in the insert's
  fence: a text its writer deleted in the target is left out and named in
  `forgotten_chunks`, as it is for a chunk stored in the target, and an unfinished erasure
  of the target holds the call back.
- A label with a person entry stores the chunks as that person's, under their login handle
  (`labels.person_user`). An import that names another user, or with no user pinned or
  named, a chunk that names another user, is refused 422 `person_entry_user`.
- Chunks per-item reads attribute are refused 422 `derived_from_mirror`
  (`labels.refuse_drawn_from_items`, `evidence_transfer.IMPORT_FROM_ITEMS_TEXT`), as a
  decision's text is: an imported chunk is served to every reader its label admits, never
  through an item's access list.
- A label that names more namespaces than `write_label_max_namespaces` refuses the call
  422 `label_too_wide`. A record or label state that cannot be read refuses it 503
  `derivation_pending`, and a label that names or drops a namespace while a live build does
  not store labels refuses it 503 `rollout_incomplete`, as any labelled write is refused.
- A call that would store a chunk with no user under a label, in the shadow or in the
  target with a removal, is refused 503 `rollout_incomplete`, with `retryable: true`,
  while a live build is older than `label_scope.IMPORT_CHUNKS_MIGRATION`
  (`evidence_transfer._refuse_unbound_labelled`, `instances.fleet_at_cached`): that
  build's user erasure matches a chunk in the shadow under the shadow's name alone and
  would leave it, and it names a chunk in the target by every link at its session and
  index, so a chunk a removal hides would name and hold the one beside it.
  `loom doctor --rollback-to` refuses a rollback below that migration while such a chunk
  is stored (`rollback_import_chunks`).

Nothing is stored in any of these cases.

The import's audit row carries the label fields of the chunks' label
(`evidence_transfer.import_audit_subject`, `labels.audit_fields`), and a call that stores a
chunk is counted by what its label rests on (`labels.count_stored`). A user erasure deletes
a chunk stored with no user, and its links, when the user holds a row of its parent key
under the same target, in the target or its shadow, whichever of the two holds the chunk
(`predicates.USER_CHUNKS`, `predicates.chunk_source_user`); a capture's chunk a label
stores in the shadow is matched the same way.

A digest takes no label: it is written only where it repeats its source rows exactly, and
served only to a reader of every one of them (`resolves_source`, [derived
rows](#derived-rows)). A call that sends no chunk to write computes none. A chunk keeps its
label across an export and an import only when the import's runs recorded that export: a
bundle file imported by a run that read nothing is stored as content from outside Loom.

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
  rewrites or tombstones rows it read with their label columns, it stores a conversation
  turn (`stores_turns`) with the per-item outcome alone, it stores content without a
  computed label yet (one of these marked `per_item_only` still takes the outcome its
  item reads settle, [outcomes](#outcomes)), it rewrites a row it read with the content
  it sends, or a change request's text it accepts, under the writer's label joined with
  the row's (`REVISES`: `memory.update`, `memory.update_by_id`, `memory.amend`,
  `memory.move` and `memory.change_request_decide`, [revisions](#revisions)), it
  computes a label and stores its row in the namespace itself, refusing a label that names
  a namespace (`IN_NAMESPACE`: `memory.record.write`, [typed records](#typed-records)), or
  it stores content a client carries in, labelled from what its caller's runs read and
  refusing text per-item reads attribute (`CALLER_READS`: `memory.import_evidence`,
  [evidence imports](#evidence-imports)). An op may take content when its input has a
  field a tag or name rule calls content (`content_fields`), a string field no rule
  classifies (`unclassified`: input models need not classify their fields, so a text field
  under any other name counts), or when a hook sends it session text (`session_content`).
  An op that takes no content and stores rows built from rows it read (a copy, a merge, a
  promotion, `memory.apply_everywhere`'s revision) is listed in `DERIVES` with whether its
  rows carry
  their sources' labels or are stored unlabelled; no check finds such an op, so the list
  is kept by review. An op sets at most one mark, and every marked op has an integration
  case (`tests/integration/label_store_cases.py`). An ingest op that names a source
  declares each item through `labels.source_entry_declaration`. The copies
  (`memory.copy_to`, `memory.cross_promote`, `memory.copy_rule.run`) take no content and
  write a row read from another namespace: they are listed in `DERIVES` as carrying the
  labels of the row they copy (`labels.label_for_copy`), a source's
  [default label](#reading-a-labelled-namespace) included.
- **Workers.** Each row of the worker registry has one row in
  `server/workers/derivation_census.py`: it writes no content row (`no_content`), carries
  the label columns of what it rewrites (`carries`), reads no shadow so writes no
  content a label names (`skips_shadow`), labels what it derives with the union of its
  inputs' (`union`), stores what an upstream carries in under the implicit declaration
  (`ingest`), or stores content with no label computed yet, as the op it replays does
  (`unlabelled`). A `skips_shadow` worker also leaves out a row of the namespace that
  carries removals (`reach_removed`), since what it writes carries none
  ([Derived rows](#derived-rows)). The curator is `carries` for the rows it rewrites; the
  review candidates and correction plans it drafts store no label column, so it drafts
  them from passages that went through `labels.derive_from`, of documents that carry no
  label set and no removal, and a drafted answer is served to an administrator of its
  namespace whose label condition keeps the document it cites
  ([drafted answers](curator.md#drafted-answers)).

A new op, worker or insert fails the census until it is classified.

## Derivation legs

A derivation leg is a worker, or a step of one, that writes rows built from stored rows
for no request. Each is a row of `DERIVATION_LEGS` in `server/workers/derivation_census.py`
that names the function the leg enters at and how its rows are labelled:

- `labels`: each row's label is computed before the row is written, by
  `labels.derive_label` (or `labels.label_for_write` where a request is bound). It takes
  the target namespace and the stored rows the row draws on, and labels the row as a
  bot's write citing them: each source namespace's entries and its default label's, every
  entry of a source's label and the holder of every removal it carries, judged under the
  target's facts. The target itself drops out, so a row derived within its sources'
  namespace carries removals only, and one derived into another namespace names the
  sources'. A source in an access mirror other than the target refuses
  (`derived_from_mirror`), since each of its documents is read through its own access list:
  a decision mined from a mirror's document into that mirror names no mirror. Label state
  that cannot be read refuses as `derivation_pending`. A copy rule's copy is labelled as
  its owner's copy (`labels.label_for_copy`, [above](#lapsed-removals)), which counts as
  the computation too; a copy with no principal behind its writer is labelled by
  `labels.derive_label`.
  `loom decisions extract` and the `decision_mining` worker's leg are `labels` legs;
  [Mined decisions](#mined-decisions) holds their rules.
- `carries`: the rows carry the label columns of the rows they were built from
  (`labels.removals_of`, `labels.joined`).
- `skips_shadow`: the leg leaves out every shadow row and every row that carries removals
  (`labels.derive_from`, `summary_sources.verified_summary_batch`), so its rows need none.
- `no_content`: the leg writes no row of a labelled or dependent table.

`tests/unit/test_derivation_legs.py` walks each leg's calls from its function through the
server's own functions, at most six calls deep, and fails when the leg's rule does not
hold before its first write of a labelled or dependent row. A write is a statement that
inserts into such a table (`_insert_sites`), in the function, in a function nested in it
or held in a module constant it names, or a call of a write entry that stores the row its
caller gives it (`memory.set`'s, `decision.record`'s, a kind row's or a record's, and the
memory insert), unless the call is a dry run. The walk fails on a `labels` leg that
reaches no label computation, or reaches it only after the write, and a leg
of another rule that reaches the computation, whose rule is then `labels`. A worker's leg
takes a rule its census rule allows (`labels` or `carries` for `union`, `skips_shadow`
for `skips_shadow`), and every `union` or `skips_shadow` worker of the census has a leg. A
walk from each worker's pass, twelve calls deep, finds a write only for a worker whose
census rule is not `no_content`, and every insert under a `workers` package is in a leg's
walk or is a carry the census lists.

### Mined decisions

`loom decisions extract` and the `decision_mining` worker label each decision from the
document's served row into the namespace the decisions go to, joined with the labels of
the decisions its placement shows the model (`decision_lineage_write.CandidateReads`).
[Decision lineage](decision-lineage.md#versions-and-scopes) has the placement steps. A
per-item document's decisions go to its namespace's mirror and take the mirror's label,
with no item entry and no item set: the leg answers no request and reads no item for a
person. Who reads such a decision is the current list of the item it governs from
([per-item decisions](decision-lineage.md#per-item-decisions)), not its label.

- **Where the label is kept.** A decision whose label drops namespaces stores the
  removals on its row, after their removal entries, and on its record and the record's
  field rows, which a read then leaves out as it leaves out the row. A version said
  before a decision's current one stores the removals of the decision's row on its
  closed record. A record write that carries a label, or folds over a record that does,
  writes no conflict row: `loom.memory_record_conflicts` has no label columns, and
  `memory.record.conflicts` serves a row to every viewer of the namespace who reads both
  of its records ([reading labelled rows](#reading-labelled-rows)).
- **Postgres record heads.** Under the Postgres memory authority, whatever label a record
  head stores, a live record read judges a record by its writer's row (`pg_records`), and
  a record write judges the head it replaces by that row too. It folds onto the head only
  when the request is served the row, keeps none of the head's values when the row carries
  a label and belongs to another writer, since reads judge the new record by its own
  writer's row, and quotes the head in no conflict row when either row carries a label.
  The record and its field rows it publishes to ClickHouse carry the label of the
  decision's row, and the head's closed version the label the head was published with, so
  the record history and the record query leave a version out as on ClickHouse; a head
  that stores none closes with its writer's row's label at the close ([every rewrite
  carries them](#every-rewrite-carries-them)).
- **Revisions.** A decision the document still states is revised, the next time the
  document is mined, when its row lacks one of those removals. The decision mining worker
  does not mine a document again for this alone: on a document unchanged since,
  `loom decisions extract` revises its decisions. A row the run leaves as it is (pinned,
  attested, edited or restored by a person, or with a recorded outcome) keeps the label
  columns it has; while it lacks one of the removals, the run leaves it whole
  (`deferred`), its edge from the document included, so the document's newer quotes reach
  no reader the removal leaves out. So does a decision the document is one of several
  sources of.
- **Placement.** The decisions a candidate's placement finds are shown to the model only
  once their label joins the candidate's: when one passes on a removal its document does
  not, every row the candidate writes carries it, and when the joined label names a
  namespace they are not shown and the candidate is new. A farther decision that would
  add a removal past the closest one is not shown with it; when the model names no
  target among those shown, a second call shows it the farther ones, which join the
  label the same way. A candidate is placed only onto a decision whose row carries every
  removal of its document's label and of the other decisions shown, and a decision whose
  row lacks one of its document's is left out of the search before the closest five are
  taken.
- **Link scopes.** A candidate whose label carries a removal that no link scope holds is
  compared with no decision of another link scope. One a link scope holds does not stop
  it, since comparing with that scope passes the same removal on. A decision of another
  link scope that carries a removal some other namespace than the candidate's holds is
  left out before the closest are taken (one the candidate's namespace holds passes
  nothing on to a row there). The others are compared when every reader of the
  candidate's namespace reads their namespace: they join the candidate's label one by
  one, most similar first, up to the five shown, and the candidate then carries each
  namespace's removal. A namespace some reader of the candidate's does not read is left
  out, and its decisions keep the candidate off no other namespace's. A decision compared
  again that the run does not write after the comparison (left as it is, or one the
  document is one of several sources of) takes no such removal, so a namespace whose
  removal it lacks is left out the same way, and it is compared only with the namespaces
  whose removals it carries. One of the document's own that the run would leave unchanged
  is compared before that is settled, and revised with the removals the comparison passes
  on. Unread link scopes defer only a candidate whose label carries no removal.
- **Reads that do not join the label.** The read prompt and the support check also show
  the model the decisions the document already holds an edge on (their category and
  scenario, and the statement its edge names). What the model answers about one lands on
  it only when its row carries every removal of the document's label, since a candidate
  is placed only onto one that does: a row that lacks one is revised with it, or left
  whole with its edge when the run leaves it as it is or it holds other sources' versions
  (**Revisions** above). The answer lands as its key kept, a verdict that it is still
  stated or a change placed onto it, served with its row, and a candidate under another
  key is a decision of the document's own, whose outcome and reasons the support check
  finds stated by the document's quotes. Joining them would pass the removals a decision
  took from its other sources on to every decision of the document, and keep each of its
  candidates off every decision that lacks them.
- **Verdicts.** The run writes in no request and judges the peers of each decision it
  writes in the scope of no principal ([reading labelled rows](#reading-labelled-rows)),
  as the cascade, re-derivation and a narrowing's split do: a decision that carries a
  removal entry whose rule lapsed flags none of the run's decisions `conflicted`, and,
  pinned or attested under another key, keeps no candidate unwritten as `already_recorded`
  (`decision_extract._frozen_restatement`). A key whose rows all carry such an entry takes
  none of the places that check reads, but the search that proposes the keys is a plain
  read and still counts its rows in its fetch: where several such decisions rank above the
  conflict threshold, a frozen decision every reader reads that ranks past the fetch is not
  read. The run's own rows, the placement search and the comparisons above read with the
  plain filter, as a read with no caller does.
- **Refusals.** When the label names a namespace (the document's own label does, or the
  decisions go to another namespace whose readers do not all read the document's),
  nothing is mined and the run reports why: a decision's record is kept only beside its
  writer's row in the namespace itself, so a decision stored in the derived shadow would
  lose its record.
- **Documents stored apart.** A document whose own label names a namespace or a person,
  or carries items, is stored in the namespace's derived shadow, and no run mines it. A
  run has no caller, so it is served the namespace's own document alone; it reads the
  shadow's head, without its text, only to say why. `loom decisions extract` of an
  address whose only live document is there exits 1 before any chunk read or model call,
  and its error says the document is stored apart, naming the address it was given and
  nothing of the label (`document_reads.stored_apart`). An address with no live document
  under either name answers `no live document`, and so does a copy of an assigned source
  nobody verified within the bound, which no read serves: its shadow is not read. The
  `decision_mining` worker's scan and backfills read each home's derived shadow beside
  the home and give such a document no mining row (`decision_mining._stored_apart`). The
  pass's outcome in `loom.worker_status` counts in `stored_apart` the documents of its
  sources the pass found there with no live document at their address in the home, and
  names none of them. A document beside a live one in the home, such as a person's kept
  version, is not counted, since the home's document is mined. A pass counts each such
  document it reads, so one the next scan reads again (written within the scan's clock
  margin, or written again) counts in both.
- **Waits.** A label that cannot be stored yet (`rollout_incomplete`) or read
  (`derivation_pending`) stops the run too, as a wait (`ExtractReport.label_wait`), and so
  do removals until every live build keeps them on a decision's record
  (`decision_gates.removals_ready`, migration 464 with no statement): an older build's
  rewrite of the decision would write its record without them. So does a document written
  again between the read of its row, which its label comes from, and the read of its
  chunks (`document_revised`): its newer text would take the older label. The run's error
  names the reason and what it waits for. A candidate's joined label that cannot be read
  or kept yet is a wait too: from its placement, it defers the candidate; from its link
  scopes' search, the candidate is written, or left as it is, with no set sent, so the
  next mining compares it again.
- **The worker's waits.** The decision mining worker counts no failed try for a wait and
  mines the document again on a later pass, its row waiting with reason
  `label:<reason>`; a row waiting for `rollout_incomplete` is mined again only once every
  live build keeps removals. A candidate's wait comes after the run's model calls, so it
  counts a try once the document has waited for that label `failures.GIVE_UP_PASSES`
  times in a row at its revision; a wait for another reason (its chunks, a notice, the
  fleet mark) made no model call and starts the count again. A document that carries no
  label of its own takes the label its namespace gives every document, so its label's
  wait holds for the source's other documents too and stops the source's mining in that
  pass. The pass goes on past the wait of a document that carries its own label, of one
  written again, or of a candidate (`ExtractReport.label_wait_own`).
- **Removal counts.** A decision that carries a removal, from its document's label or
  from the decisions its placement showed the model, is hidden, once the removal's rule
  lapses, from a reader who lacks the removed namespace, whatever its role on the
  decision's namespace. So what a removal of documents would do to the decisions mined
  from them (`knowledge.inspect` `decisions_of`, a source's or a legal hold's preview),
  what a restore of a deleted document brings back (`knowledge.list` `deleted_only`), and
  what `knowledge.restore` counts, count a decision only in a namespace the caller may
  read and only when the caller's scope of its target admits its row
  (`decision_lineage._admitted_heads`: `admits` on `loom.memory`'s rules, with no
  requested version, as `reads.kind_heads` and `decision_sources.source_decisions` judge
  their rows). The scope of each target is read before the heads. A row it leaves out
  counts as a key with no row, and nothing after the heads (the decision's other edges,
  the documents they name, the author of its text, its writer record, its
  memory.restore) asks for it, so the answer, the notes and the statements, with what
  each asks, are those of a decision with no row. With a caller, each of these calls
  holds the request's store figures back before it reads the edges at the document's
  address, which are of decisions in any namespace and of any label
  ([restore](decision-lineage.md#restore)). The heads read and the read of the other
  documents below take a row before it is judged, so each scope and the org decide
  before them whether the request holds its store figures back
  (`request_work.withhold_store_parts_under`): `Server-Timing` and the ledger row then
  tell a hidden row from none no more than the answer does. A worker and a call with
  auth off count every decision. A restore restores only the decisions it counts, as
  memory.restore restores no row its caller is not served, and leaves the others, in a
  namespace the caller may not read too, to the cascade's next pass (R3). The other
  documents that keep a decision live are
  judged by the same condition (`document_state.admitted_head_facts`,
  `documents.label_hidden`): one the caller's labels hide reads as an address with no
  row, so a count can say a removal retires a decision that such a document keeps live.
  That happens only while the decision's row lacks a removal entry of that document
  (**Revisions** above); otherwise the caller is not served the decision either.
- **Cascade counts.** The cascade's counts of a namespace's edges by state
  (`knowledge.inspect`'s `cascade`, `knowledge.source.inspect`'s and
  `knowledge.source.list`'s `cascade`, through `decision_sources.cascade_counts` and
  `cascade_by_sources`) count an edge only while the caller's scope of the namespace, with
  no requested version, admits its decision's row by key and id: `loom.decision_sources`
  is served only with that row, so a count of its edges serves them. The tombstone a move
  into the shadow leaves under the namespace's name is plain whatever label the moved row
  carries, so it never stands for the decision. A purged decision has no row: its
  `deleted` edge counts while the caller's condition on the namespace's own rows admits
  the label its purge recorded (`purged_label`), and a label that names another namespace
  (the key's other name, which a move's tombstone records, as does a row the purge read
  under that name) counts for no caller. Nor does a `deleted` edge a decision move's own
  clean-up writes (cause `moved`): the decision lives on in another namespace, or held no
  row here already. A move copies no `deleted` edge, and its clean-up writes no `moved`
  row over one that records a decision purged for good, so that deletion counts in the
  namespace that purged it alone. A scope that leaves no row of the namespace out
  (`LabelScope.leaves_out`) counts every other edge, those of a decision with no row under
  either name and a label not known included; an edge with no row whose purge recorded a
  label that names another namespace counts for no caller, as its `deleted` edge will, so a
  decision whose rows a purge took from the shadow is not counted while its edges wait for
  the confirm. In an org that may hold a labelled row its
  statement also reads the decision rows of the namespace and of the shadow sets the scope
  reads, under the condition, after the merge, and the key and id's rows under both names
  without it, as `labels.key_pair` does. It leaves out a decision with a row it is not
  served of, a move's tombstone aside: one a move stored in a set of the shadow the scope
  does not read, whether that tombstone stays or the memory retention window removed it,
  since the window takes each row by the window of its own name. In any other org it
  counts from the edges alone. A scope that leaves rows out keeps an edge only while its
  decision's row, a move's tombstone aside, is one it admits, in a statement that reads
  the decision rows the same way: an edge whose decision has no row (an earlier
  incarnation's, one whose row the memory retention window removed) and a label not known
  (a purge before labels were recorded, by a build that records none, or one that found no
  row of the key under either name) cannot be judged, so no such caller counts them. The
  scope and the org alone decide the form, so the statements, and what each asks, are the
  same with and without a hidden decision. A source's live decisions
  (`knowledge.source.inspect`'s and a consolidation's `decisions`,
  `decision_sources.source_decisions`) have one form for every caller: a live edge counts
  only while its decision's live, decidable row is one the scope admits, so no edge
  without such a row counts. A read of the decision rows takes a row before it is judged,
  so the scope and the org decide before each of these counts whether the request holds
  its store figures back (`decision_lineage._counted_scope`,
  `request_work.withhold_store_parts_under`). Under the Postgres memory authority the rows
  judged are ClickHouse's, which carry the label each version was published with: the
  namespace report reads them inside its projection wait, and a source's counts read what
  ClickHouse holds, where a revision or a delete not yet published reads as before it for
  a hidden row and a missing one alike.

## Derived rows

A worker that builds rows from other rows never reads a labelled row, a derived row carries
the removals of the rows it was built from, and the rows a sync step derives from an item
carry its head's label:

- A pass picks namespaces from settings that no derived shadow holds, since no op names a
  shadow, and its input rows go through `labels.derive_from` before any model call or
  text read. That drops every shadow row and every row with a label set and counts them
  in `loom.labels.derivation_skipped{worker}`. Until every live build runs
  `label_scope.DERIVED_LABEL_MIGRATION` it drops a row that carries removals too: an older
  build's rewrite of the derived row would drop them.
- No row with a label or removals feeds the entity graph, since no graph read applies
  them: the entity extractor drops such a row at every build and its candidate read leaves
  it out, and a `memory.set`, `memory.bulk_set` or revision of one states no relation and
  projects no entity or edge (`graph_holders.derives_graph`). A build that does not run
  migration 420 projects entities and edges from a row that carries removals, and the
  graph keeps them, so the graph is withheld as below.
- A row derived from heads, in `entity_summaries`, `entity_communities` or
  `conversation_threads` (and its Postgres twin), is written with `label_set_id = 0` and
  the sorted union of its sources' removals (`labels.removals_of`). The conversation
  titler titles a thread from its plain turns and stores their removals on the thread. An
  item's links, a board listing's among them, facets and derivation record (`item_links`,
  `document_facets`, `item_derivations`) copy the owner document head's label columns, its
  set id included, tombstones too, so a shadow owner's rows carry its set id;
  `item_link_ends` takes them through its view, and a source removal's facet tombstone
  takes them from the item's record, since the item-keyed facet copy holds none. An owner
  whose head took other label columns since its record was written writes its links and
  facet values again, a derive writes again each link of an extractor it holds (one its
  scan stopped at the item's budget, or one the build does not run) that carries other
  label columns than the head's, and a board listing writes again a member link whose
  owner's label columns changed. A finding's links, which a typed record owns, copy the
  removals of the record version the namespace itself holds with `label_set_id = 0`, the
  agent's link and a person's confirmation alike: a record write and a confirmation write
  again each row of the finding that carries others
  ([links](links.md#resolution-and-visibility)). A link
  target check (`link_target_checks`) carries the removals of its one link row with
  `label_set_id = 0`, and in `holder_removed` those of the rows that hold its target,
  which decide per reader whether the link resolves and never hide the row
  ([links](links.md#target-checks)). A shadow document's mark episodes
  (`document_marks`) carry the label columns of the document version each describes, and
  `withheld`, which keeps a version from every reader; a target's carry
  `label_set_id = 0` and no removals ([reading a shadow](#reading-a-shadow)). These nine
  tables are the `carries_removals` tables.
- Until every live build runs `label_scope.DERIVED_LABEL_MIGRATION`, an owner document that
  is a shadow row or carries a label set or removals derives no link, facet or record: the
  rows its source wrote are tombstoned and its record reads `pending`, so the sync's
  catch-up derives it once the release is everywhere. Each such owner counts in
  `loom.labels.derivation_skipped{worker="item_links"}`. While the fleet cannot be read,
  a wave that holds such an owner refuses with `rollout_incomplete` before it writes, and
  a board listing that holds one waits `pending`: a build that copies label columns may
  have written the rows a held-back owner would lose.
- A `resolves_source` table (`session_summaries`, `derived_facts`, the entity graph
  tables, `decision_sources`, the code and document link tables, `address_aliases`,
  `link_audit_labels`) holds no label column: a read serves its rows only to a reader of
  the source rows they came from. A session summary is served only while each source head
  is admitted under the reader's scope. The decision cascade's counts take an edge by its
  decision's row (**Cascade counts** under [mined decisions](#mined-decisions)). A purged
  decision has no row, so the purge records its label on the edge:
  `decision_sources.purged_label`, a tuple of the head's name and removal entries, the one
  label field a `resolves_source` table holds, which the counts read as a row's columns
  under that name. A worker that derives from summaries (the reflection distiller, the
  period digest) takes only a summary whose every source is a plain row with no removals.
  The reflection distiller passes over a failed session whose key holds, in the namespace
  itself, the session's own reflection, whatever removal entries it carries, which its
  write would rewrite, or a reflection of another session of the same agent and user, or an
  accepted fact of any identity, with no removals. Before the model call for any other
  session it picks, it sends the reads of the write's fact guard and pin guard, judged as
  no principal, and skips the session when the fact guard finds an accepted fact or the pin
  guard a pinned row at the key, which refuses the write even where that scope leaves the
  row out. Both skips are one count, `keys_holding_facts`. Any other row there, such as a
  proposal that carries a removal entry, an unpinned accepted fact whose removal lapsed,
  or a row in the shadow, does not stop it
  ([reflections](../features/memory/procedures-and-learnings.md#reflections)).
  The entity graph of a namespace comes from rows of the namespace itself, never of its
  shadow, so a reader whose scope leaves out none of those rows reads every source of the
  graph, and the graph is withheld from any other reader, as below.
- The code link worker is an exception to the first rule above: it reads a labelled memory's
  text and sends it to the judge, and what it writes holds to the `resolves_source` rule
  above, but for a person's kept version (below). It rules a labelled memory by its target's
  `code_change_policy`, as reads do, since a derived shadow holds no registry row
  (`code_change.policy_for`, which `code_link_policy.revised_namespaces` and
  `apply_policies` read). Under `revise` it marks the memory's edited links due and asks the
  judge whether its changed claims still hold, for the memory's writer and under the
  shadow's name, which the model endpoint check holds as a restricted scope. A correction is
  stored as the `suggestion` of the memory's own links, which carry the shadow's name and
  its memory id. A read serves a link beside a head the caller is served that holds the
  link's memory id and was linked from the same text, files, repository and user:
  `memory.get` and `memory.bulk_get` match them that way (`code_state`, through
  `code_link_reads.current`), and a symbol's lessons match them the same way
  (`code_plane_reads.lessons_for_symbol`). A person's kept version holds the shared row's
  memory id, so where the two hold the same text, files, repository and user, a reader of
  the shared row is also served the kept version's links: a suggestion among them is the
  model's rewrite of that same text, against code the reader may read. The policy pass
  judges no id while two live heads hold it (`code_link_policy._policy_heads`, and
  `_unchanged` before each judgement and before the marks are settled): their links stay due
  behind the rest, and the head left is judged once every live link of the id is its own
  (`code_renames.belongs_to`). The pass's counts and errors are the deployment's
  (`workers.status`, served to a platform admin), its model spend is the org's, as a
  labelled write's embedding is, and it writes no audit or request ledger row.
- A worker that writes `loom.memory` rows through a memory op (the profile fold, the
  structured profile) leaves out a row that carries removals, since the op stores none of
  them. Both read their sources without such a row or a labelled one
  (`profile_sources.CURRENT_FACTS`), and the structured profile's digest and count, its
  tags and the status `profile.structured` answers, take in the same facts. Every reader
  of the namespace reads each of them, so the status is the same whatever its caller is
  served, and the profile row's tags count no fact hidden from a reader of the row. The
  digest's scan reads the namespace's facts by its name, those a removal hides too, so
  `profile.structured` holds its store figures back in an org that may hold a labelled row
  (`request_work.withhold_store_parts_in`).
- The entity suggestion pass stores one row per pair of entity addresses, with the count of
  items that mention both, and serves it to every admin of the namespace, and the worklist
  counts those rows. It reads the mentions and co-mentions of the namespace's own items that
  carry no label set and no removal entry alone, on the newest version of each link
  (`item_links.MENTION_FORMS_SINCE`, `CO_MENTIONS`), less the copies a read of the namespace
  withholds now (`copy_freshness.withheld`, once a window), and plans no window while it
  cannot read what is withheld. A removal in force can lapse when a grant or setting changes
  ([lapsed removals](#lapsed-removals)), and no pass restates a pair then, so an item that
  carries one opens no suggestion and counts in none, even while every reader reads it. Each
  window checks a page of the open suggestions again against the same items, so a count that
  took in an item given a removal since, or a suggestion whose mention only such an item
  names, is served for at most one lap of them; a suggestion whose mention only a withheld
  copy names is kept, counted without it
  ([the suggestion pass](entity-identity.md#the-suggestion-pass)).

Reads of a `carries_removals` table take the label condition, as reads of a labelled table
do. A thread title or an entity summary whose removals hide it from the reader is not
served. No graph read tests a removal, and the graph keeps the entities, names and edges
a build that does not run migration 420 projected from rows that carry removals, so a
namespace's graph is withheld whole from a reader for whom any removal of the namespace
lapsed or whose removals could not be read (`graph_support.withheld`). Such a reader is
served no relation, neighbour, walk or path (`facts.*`), no hub or ranked entity
(`memory.outline`, `namespace.summary`), no memory by a shared entity
(`memory.backlinks`), no community, outline community or community id, and no graph-mode
expansion, relation match or entity boost of a search. Its entity identity answers each
name as written, with no alias, and `entity.decide` answers 503 `identity_unavailable`.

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
condition, so it holds the labelled rows its caller may read; a shadow that holds no label
set the caller reads is not read. Each memory row carries its `input_namespaces` and
`reach_removed`; the set id is computed again on restore, and the cited run is left out.
Until every live build runs `label_scope.DERIVED_LABEL_MIGRATION`, a snapshot that would
hold a memory with a label, a removal or a cited run (`derived_from_run`), under either
memory authority, refuses with 409 `PRECONDITION_FAILED` (`reason:
"labels_not_in_release"`) and exports nothing, as the snapshot of a build that does not
run migration 420 does: such a build ignores the label fields, and would restore the row
into the target without its label.

None of a snapshot's store figures (the `ch` and `pg` parts of `Server-Timing`, the ledger
row's `out_ch_*` and `out_pg_*` columns) follows a row its caller's condition leaves out:
a row of another label set in the shadow, a row of the namespace that carries a removal
the caller does not hold, another person's row of a set the caller reads on their own rows
alone, another person's kept row, or an audit row whose label the caller's scope does not
admit. Its `app` and `handler` time in `Server-Timing` still grows with those rows, as a
lookup's does. Each statement of `namespace.snapshot` is of one of four kinds. One reads
only what the scope and the rows served name: the scope's own load, the grants, the items
of the sets the caller reads, the snapshot's own row. One reads the namespace and its
shadow by their names, whatever the condition leaves out, and the request holds its store
figures back by its scope and its org, decided before the read, as the other scans do
([reading labelled rows](#reading-labelled-rows)), under either memory authority. The
ClickHouse scan applies the condition after the merge. Under Postgres each page takes the
next 1,000 heads by key and tests the condition on them alone
(`pg_memory.served_heads_page`). A page statement reads at most its 1,000 live heads, and
the deleted heads among them. A head the condition leaves out sends back nothing but the
key that ends its page, and a page with no head served still moves the read on. The count
of the shadow's kept rows, which `kept_left_out` reports whoever may read them, by design,
reads every row of the shadow and counts in none of the request's figures, even where the
request keeps them (`snapshot_rows._kept_rows`, `ch.uncounted_in_request`). The audit
tail's reads and its label filter run as private work (`audit_pages.filled`).

`namespace.restore` stores a row with entries in the target's shadow under the set id of
its entries, and a plain row in the target. Before any row, it stores each label set under
the shadow and each removal entry in the target's summary (`labels.record_write`): a
removal entry the summary lacks would hide the row from no reader. A labelled row waits
for every live build to store labelled rows, and a removal for every build to apply them
(503 `rollout_incomplete`). Once the rows are in, the live version of each restored key
under the other name (the shadow for a row restored into the target, the target for one
restored into the shadow) is tombstoned (`snapshot_rows.supersede_other_names`), so the
key has one current version. A row the insert left out, because its key turned protected
since the restore judged it, supersedes nothing. The versions under the other name are
read whatever the caller may read, in one read, and split by the request's label scope of
the target, which is read whatever they hold: one the caller is served is tombstoned on
the request, and one it is not served the same way as private work
(`labels.supersede_unserved`), so the request sends and counts what the same restore of
keys with no such version does (**Supersede** in [one current version per
key](#one-current-version-per-key)). A version a person pinned or verified stays, as does
a kept one. A failure to tombstone a version the caller is served fails the restore, and
one of a version it is not served is logged from no request and leaves that version for
the key's next write. The restore writes no incarnation. The payload of a build that does
not run migration 420 has no label fields: a row of it takes the label of the stored
version it matches, and any other row is written as the caller's content, as for any row
no version or seal verifies (below). Such a build ignores the label fields and restores
every row into the target unlabelled. So a snapshot holds labelled rows only once every
live build runs the migration, and one taken since is restored only by a build that runs
it, after a rollback too: no check sees a payload its client keeps
([upgrades](../operations/upgrades.md#rolling-back-below-the-label-releases)).

`loom instance export` exports the memories of each namespace and of its shadow, and in
its `labels` section each namespace their entries and removals name, with its incarnation
at the export. It leaves behind a document that carries removals
(`documents_with_removals` in the manifest), since a document lands through
`knowledge.upsert`, which stores none, and a document of a derived shadow
(`documents_labelled`). It carries the deletion refusals of each namespace but not of its
shadow, where `memory.delete` or an erasure records the refusal of a labelled memory's
value, which keeps that value from being written there or in the namespace again. So when
the shadow of a namespace whose content the export carries holds such a refusal, the
export refuses before it writes anything and names each such namespace
(`instance_export.refuse_shadow_refusals`, which reads the Postgres table under the
Postgres memory authority). On import an entry or a removal that names a namespace the plan
lands, at the exported incarnation, names that landing at the destination's incarnation
of it (`labels.remap_entries`), and the label sets and removal entries are stored before
the rows. A row with an entry or removal of an earlier incarnation, one erased since, is
held by no reader of the source and is left out (`memories_of_erased_labels`). An entry
naming a namespace the plan does not land keeps its name. The plan refuses it while the
destination org has a namespace of that name or the plan lands one; otherwise the import
gives the name a fresh incarnation first, so no namespace made under it later reads
those rows. A key the destination holds under the landing or its shadow is not imported
again, so it keeps one current version. The plan refuses a labelled row until every live
build stores labelled rows, and one with removals until every build applies them. A merge
stores a memory through `memory.bulk_set`, which labels only the import's own writes, so
the plan refuses a merge of a row that carries a label or removals: land the namespace as
a created one. A person entry (`user:<p>`, or a bot's form `user:<p>/<bot>`) names the
destination user the plan maps the person to, and keeps the bot's form only where the plan
maps the bot too; a row whose label names a person the plan drops or never planned is left
behind (`memories_of_dropped_users`), as that person's own rows are.

`loom instance export` carries no row whose label carries [per-item
entries](#per-item-entries): a bundle carries a label as its entries alone, and the import
would serve the row by them. It leaves behind every shadow row whose label set it did not
read, before the rows, as one that carries no items (`memories_with_items` in the
manifest).

A namespace snapshot is a bulk read (`per_item_scope`). It reads the namespace under the
caller's own item check with no collection limit, and holds apart, in `labelled_memories`,
each per-item row (one whose label set carries items, or whose label holds a person's kept
entry) that the request's scope serves: by default the caller's own (its writer actor
wrote it), with `include_per_item: true` every one read, less another writer's row that
carries an item of a collection whose `bulk_per_item` refuses the caller, and with `false`
none (`snapshot_rows.read_namespace`). Each such row carries its items. Every row read and
not served is counted in the answer's `applied` entry, and `kept_left_out` counts the
shadow's live kept rows the payload does not hold. The snapshot leaves rows out after a
read with no clamp, rather than passing the scope's `rows` as the read's `per_item` mode,
because it counts each row it leaves out, and a read in that mode never sees them. The
item memo of a request is keyed by the per-item scope a check runs under
(`namespace_labels.item_view`), so the snapshot's unclamped read neither takes nor leaves
an answer for the request's own reads. The audit tail drops the `knowledge:` references of
the subjects it serves (`audit_label.without_items`).

Each payload row carries `seal`, an HMAC under a key derived from the deployment's
sealing root (`secrets_at_rest.mac`), over the row as served, less `seal` and the version
number, with the payload's org and source namespace (`snapshot_rows.seal_text`).
`version_text` carries the version exactly, since a JavaScript client rounds a number
above 2^53. A deployment with no sealing root seals nothing. A restore decides each row's
label before its first write (`snapshot_rows.restore_plan`):

1. A row whose memory id, version and text match a stored version of the org, in a
   namespace or shadow whose target the caller administers, takes that version's entries,
   removals, label set's items and item set id (`store.find_history_targets`). A row with
   no `version_text`, from a payload an earlier build took and a JavaScript client may
   have saved with each version rounded to a double, matches the stored version of its
   text nearest the number it sends, within two units in the last place of that double
   (`snapshot_rows._version_span`). A grant that cannot be read answers 503.
2. Otherwise a row whose seal verifies under the current or previous root takes its own
   entries and items, its item set stored before its label set.
3. Any other row is written as the caller's content, under `labels.one_call`: its
   namespace entries and removals, its items dropped, joined with the label the caller's
   reads give a write of content into the target that declares nothing, as an ingest
   write's implicit `labels: []` (`labels.restore_reads`), and settled by the caller's
   per-item reads as a write's label is (`labels.restored_label`). A person entry of the
   caller's own, plain or kept, stays and files the row under that person. A row with a
   person entry that names anyone else (`labels.held_by_writer`) is not written, since it
   would be stored in that person's scope. A kept or labelled row is tagged
   `restored:<snapshot_id>`.

A decision's or another kind's row whose label from any of the three is stored apart is
not written and is counted in `skipped_kind_row_apart` (`labels.kind_row_apart`): it would
lie in the target's derived shadow, beside no typed record. The count is of the payload's
own rows, judged by each row's type and tags. Such a row that matches a stored version
the caller is not served (`labels.served_by`, under the caller's label scope of the
version's namespace) is left out and counted whatever that version's label, so the count
says nothing of where such a version lies, in the shadow or in the namespace behind a
removal entry, only what a read of it already answers. Such a row matched to a version
the caller is served, and every other such row, is judged by the label the plan gave it.

The plan's read of the stored versions finds each payload row's version wherever it lies,
in a namespace the caller cannot read and under a label it is not served too, and the
reads after it follow what it found: the reach check of each namespace that holds one, the
item sets of a matched version's label in a shadow, and the caller's label scope of a
matched kind's row's namespace. So a restore that matches a payload's memories to stored
versions holds its store figures back (`request_work.withhold_store_parts`), decided by the
payload alone before that read (`snapshot_rows._by_version`). Neither the `ch` and `pg`
parts of `Server-Timing` nor the ledger row's `out_ch_*` and `out_pg_*` columns tell a
version the caller may not read from none, or where it lies. Two channels still grow with
those reads: the request's time (`app` and `handler` in `Server-Timing`, `latency_ms` on
the ledger row) and the ledger row's `out_ch_share_wait_ms` and `out_ch_share_peak`, whose
peak can follow how many namespaces hold a match, as their reach checks run up to 16 at
once (`authz.REACH_CHECKS_AT_ONCE`).

`namespace.rollback` plans and applies the namespace and its shadow, each by its own
history and within one `max_keys` bound, so a reinstated version carries the label it was
stored with and nothing of the caller's reads, under the name that stored it. The
shadow's history is read within the shadow's own retention window, its org's default,
else the table's (`retention_stamp.index_ttl_days`), which a shadow row keeps whatever
its target sets; the namespace's window bounds the namespace's history and the `as_of`
refusal. Under the Postgres authority each version is read back from the journal of the
name that stores it (`pg_memory.revisions_at`), whose floor, redactions and erasure
evidence decide what comes back. What it reports is a read for its caller,
an administrator included, of each name whose rows the caller may not read whole
(`namespace_rollback.leaves_out`): the shadow, and the namespace itself where it carries a
removal entry the caller does not hold. So it is made
of those names' keys the caller sees change: those whose head and version as of the
instant its label scope admits, and those of which it admits one row. A row of the
namespace that carries such a removal counts as a row of the shadow the caller does not
read does, and a caller who holds the removal reads the namespace whole. Such a key comes
into its reads when the version then is admitted and live and the head is not, and counts
under `reinstate` with no version it replaces. It goes out of them when the head is
admitted and live and the version then is not, and counts under `remove` with no version
it goes back to, as a key created since does. When the admitted head is a delete over a
version then the caller does not read, the key is gone already to the caller, as one born
after the instant and deleted since is: it counts under `skipped_already_gone` and is
settled, so it takes no place in the bound, and no write reaches it. The dry run says what
the caller then reads. A key whose only admitted row is a deleted version then changes
nothing the caller reads and is not one of its keys. The change read of such a name
renders the request's condition, with no requested version, over both sides of each change
row (`namespace_rollback.label_terms`, `store.LabelTerms`), so a removal the caller does
not hold leaves out the side that carries it, on `loom.memory`'s columns, so a row of a
set the caller reads on its own rows alone (`LabelScope.own_only`) is admitted where it
wrote it. The `max_keys` bound, `truncated`, the plan and the protected count are of those
keys, a head the caller does not read is never marked protected, and a key the caller does
not see change takes no place in the bound. A key that comes into the caller's reads takes
none either, since whether it is written depends on the head the caller does not read: it
comes after the others, and the same statement counts every such key under `reinstate`
(`seen_reinstate`), those past the bound too, so that count can exceed `max_keys`. The
counts come from the read's first row, so they hold when the namespace's keys fill the
bound. A key that goes out of the caller's reads is one created since to the caller, and
the call writes it as one: it takes its place in the bound, sets `truncated`, sorts with
those keys and is counted within the bound as they are, the sample lists every name's keys
in key order, and the call tombstones its head under the head's label as it tombstones a
key created since (`rollback.plan_rollback`), so its row, the `memory.revision` row that
row commits under the Postgres authority, its webhook and what `memory.history` lists the
caller are those of a key created since. The call writes each key of such a name only over
the head its plan read: a head written since, whatever its label, is left and counted
under `skipped_already_gone`, for this key, a key created since and a key to reinstate
alike (`namespace_rollback.apply_rollback`), so the call writes over no head the caller
does not read and notes no label of one, and `sample` and `held` do not name such a key,
whatever its label (`namespace_rollback.readable`). The version then is not written back
over that head. The key's head would then be one the caller does not read, and a hidden
head drops its key from the caller's history, its reads at a past time and the change feed
([reading labelled rows](#reading-labelled-rows)), where a key created since lists its
delete; that version's `memory.revision` row, labelled as the version is, would be one the
caller is not served where it is served the delete of a key created since. One head serves
each reader the same row, so no label on the rows written could give the head's readers
the delete and the version's readers the version. Nor can the pass write the version then
back after the call's tombstone: the head would again be one the caller does not read. So
the key stays deleted to the readers of the version then until an administrator who reads
it returns the key: a rollback to the same instant that names the key in `memory_keys`
writes that version back, by the call when that administrator reads the deleted head too,
else by its pass, as a key that comes into its reads. `memory_keys` matches by key alone,
so that rollback also sets back the key under every other agent, user and session, in the
namespace and its shadow, wherever it changed since the instant. A reader of that version
without the administrator role cannot run the rollback, and no other op writes that
version back. That is the trade-off taken: what the caller is served stays independent of
rows it does not read. A reader of both rows is listed every version, the delete included.
A key no plan writes, protected or settled, takes no place in the bound the namespace and
its shadow share either. The oldest version that bounds `as_of` is the oldest the caller
reads: of a name it reads whole every version stored under it, read by its name alone, and
of a name whose rows it may not read each version the scope admits, judged by its own
label and removals (`store.earliest_readable_version`). The reads that judge such a name's
rows pass over rows the caller does not read, so they run as private work under the op's
name, the reads that judge which keys the sample may name among them, which read the head
of a key that comes into the caller's reads (`namespace_rollback.readable`), and the suite
hold's reads of such a name's covered keys, which leave out a head written since the plan
(`namespace_rollback.held_by_suite`): no statement, `Server-Timing` part or span of the
request depends on those rows. An applied rollback
leaves its statements' count and bytes out of `Server-Timing` and its ledger row's
statement figures out too (`request_work.withhold_store_parts`): the apply reads each
key's head again by identity as it writes, whatever label a head written since the plan
carries. The call notes, for its audit and ledger rows, the version then of each key that
comes into the caller's reads, which the pass writes (`namespace_rollback.note_seen`), as
its own writes note the rows they write (`audit_label.note`). So its ledger row withholds
its arguments (`ARGS_WITHHELD`) and its audit row carries the labels of the keys
`memory_keys` names, whichever of the two writes them. Without `memory_keys` the call's
audit row names no key, so each such key, past the read's bound too, only marks the
request as one that touched a labelled row (every row of the shadow carries a label, and a
row of the namespace the caller does not read carries a removal), and nothing is read for
it. An applied call whose scope leaves out rows of the namespace itself marks the request
so whatever the namespace holds: the row the caller reads of such a key may carry no
label, as the head of a key created since need not. With names, the version then of each
such key is read by identity, unless some of those are past the read's bound: then one
read takes the labels of every named key that comes into the caller's reads
(`store.rollback_incoming_labels`), so the audit row carries the same labels whatever the
bound. These reads run on an applied call alone, as private work, and its store parts are
withheld. The call logs one line, with the counts it answers. Under the Postgres authority
the call waits until ClickHouse holds what it reads (`namespace_rollback.wait_published`),
as a read made for a caller waits ([waiting for publication](#waiting-for-publication)): a
name the caller reads whole at its barrier, and of a name whose rows it may not read only
the revisions its label scope admits. A probe and one statement find those
(`pg_memory.unpublished_any`, `pg_memory.unpublished`): the owed deliveries of those names
and, on self-managed replicas, their delivery markers, each judged in SQL by the label of
its journal row (`label_scope.pg_namespaces`, the twin of `admits`), a revision whose
journal row is not found kept. In those names a direct write's marker names no revision and
marks no table a rollback reads, so it is not read; a name the caller reads whole is
confirmed at its barrier, every marker included, so on self-managed replicas a captured
chunk's marker there can still hold the call or make it answer 503. The statement reads at
most 1,000 owed deliveries and 1,000 markers of each name; while a name holds more it is
read again, and past the wait the call answers 503 `PROJECTION_BEHIND`. The call waits
once: one deadline, `LOOM_PG_PROJECTION_WAIT_MS` from before its waits, bounds the barrier
of the names it reads whole and the wait for those revisions, and the deadline moves on by
the time the probe and the statement take, so they are not taken from the wait. On
self-managed replicas the call confirms only the markers of the revisions it keeps, those
their publication leaves included (`pg_admission.wait_kept`), in a confirm of its own that
no search's shares. Both conditions pass over every revision of those names, so they run as
private work. Below that bound its 503 `PROJECTION_BEHIND` and its wait therefore follow no
write to a row the caller does not read, though each such write still owed costs that
statement a probe of its journal row, and the plan of what it reads misses none of the
caller's committed writes. A revision the caller does not read that ClickHouse lacks is
published before the pass reads it (below), so the counts of a key of which the caller
reads one row follow what ClickHouse held when the plan read it, as they would had that
write come after the call. Such a revision is not in the plan either, but the apply reads
each head from the authority: at a key the call reinstates or removes in a name whose rows
the caller may not read whole, that head is not the one the plan read, so the call leaves
the key and counts it under `skipped_already_gone`, as it does a head written between the
plan and the apply (`namespace_rollback.apply_rollback`). The checks before any write and
the suite hold leave such a key out too (`namespace_rollback.refuse_before_writes`,
`namespace_rollback.held_by_suite`), so neither a refusal, `held_total` nor what they name
follows that head. The commit compares a row of the shadow with the namespace's head of its
key too, and takes a row whose text that head serves. The call's suite hold makes that
compare only over a head the caller reads: one a removal it does not hold hides counts as
serving other text, so the key is held and the apply answers 409 `CHECKS_REQUIRED` before
any write, where the commit would have taken the row, rather than `held` telling the caller
what that head serves. Two windows remain where the commit's own compare decides: a
requirement published while the call applies, which each batch's commit reads again, and a
namespace head that a removal the caller lacks hides, written over a readable one before the
shadow's batch commits. There the 409 follows what that hidden head serves. The write checks
each head again, under its fences on ClickHouse as the Postgres commit does, and compares
them before its admission (`heads_first`). A head written after the apply read it, whatever
its label or what it holds, has the batch written again from a fresh read on either
authority, which leaves that key: the commit refuses the batch over it
(`pg_memory.HeadChangedError`, or `SourceDeletedError` for a delete under a live version
the batch sets back) before a required suite, the review rule or a protection judges it
(`namespace_rollback._write`, `namespace_rollback._Moved`), so neither the answer nor the
statements the call sends depend on what that head holds. A head protected since has the
batch written again the same way. A batch refused past `LOOM_PG_ADMISSION_ROUNDS` reads
(`protection_gate.rejudged`), or, under the Postgres authority, when the organisation's
blacklist or grants change while a batch is written, ends the call with 503
`ADMISSION_CONTENDED` after the batches before it landed; the rollback sent again plans
from the new head. In a name the caller reads whole, whose rows it all reads, the call
writes over the head it reads, except one an `anonymize` expiry wrote since the plan: in
either kind of name the call leaves a key to reinstate whose head carries the expiry's
marker above the version planned, and counts it under `skipped_already_gone`
(`namespace_rollback._anonymized_since`).

A key's version as of the instant is its stored key's, whoever reads it: the newest
version at or before the instant, or the newest version above it that carries an
`anonymize` expiry's marker (`history._change_statement`), a version kept for another
person included. A read of the past leaves another person's kept version out
(`label_scope.unkept_and`); the plan does not, since it reads one history for each stored
key and writes one head there. So where versions kept for two people are stored at one
key and an expiry anonymized one of them since the instant, the key goes back to that
version: a caller who does not read it sees the key go out of its reads, and one who
reads it and not the head sees it come into them, as with any version then. No version
below the newest one that carries the marker under the name is written back.

A rollback, a dry run as an applied one, answers 503 `label_state_unavailable`
(`retry_after_s` 5, and `retryable` true, as nothing ran) before it reads a memory row
while the caller's scope hides rows the caller may read
(`namespace_rollback.refuse_short_scope`), as a plan the caller could not apply is not
computed. Either a failure a read again may clear left the scope short
(`LabelStateUnavailable`): `removals_unverified` (the removals could not be read, or the
gate check that holds a lapsed entry could not verify), `shadows_unread` (the shadow's
label sets, or the grant of a namespace one names, could not be read) or `items_unchecked`
(a set that carries items was refused unchecked). Or the scope is past a bound, which
refuses again until the org holds less (`LabelSetsPastBound`): more removals than
`label_removals_max` (`summary_unread`), which hides every row that carries an entry the
request does not hold; more label sets in the shadow than one read loads (`capped`,
`SETS_READ_MAX`), past which no term reads a set the read did not load under the Postgres
authority, nor one that carries items under ClickHouse; or more sets that carry items, of
those whose entries the caller holds, than one check takes (`SHADOW_IDS_BOUND_MAX`), or
more item rows than it loads (`LABEL_ITEM_ROWS_LOADED_MAX`, both `items_past_bound`). The
short read's flags are read first, so a rollback whose scope is also past a bound answers
the 503 a resend may pass. Only `label_removals_max` is a setting; the refusal past a
bound names the bound, and the setting for that bound alone. Under such a scope the plan
reads a key whose version then is a hidden row as one with no version then the caller
reads, so it would delete a key that a whole read sets back, and a dry run would count it
under `remove`. A key whose head the scope hides, though the caller may read it, would be
the pass's (below), which sets it back by its own history to its version then, even one
the caller does not read, so that once the caller's reads were whole again
`memory.history` would list that head ending with no delete. The refusal is decided from
the label state alone, before any memory row is read: rows the caller does not read move
it only by the label sets they add to a bound's count. Nothing else narrows the scope: the
op takes no `include_per_item` and has no census class, so it reads under the `admitted`
mode with no collection limit, and its answer holds no content, so it reads for no
audience.

The keys whose head the caller does not read, those that come into its reads among them,
are written once the call has answered, by `namespace_rollback.roll_back_apart`: a task of
the request's own that runs as private work, so neither the answer nor its counted
statements depend on what it reads and writes. A key whose head the caller reads is never
the pass's, whether or not it reads the version then: the call writes it, or leaves it as
gone already. It writes each name whose rows the caller may not read, the namespace's own
keys first when the caller's scope leaves some out, and under the Postgres authority it
first waits until ClickHouse holds every revision of those names
(`namespace_rollback._wait_apart`), for up to a minute, one pass lease's TTL, since no
request waits on it; a shutdown stops the wait as it stops a page. A wait that runs out
ends the pass before its first read, logged and audited (below), and the rollback sent
again writes those keys. One pass of a namespace runs at a time on every replica: it holds
a lease named for the org and the namespace, renewed while it runs
(`leases.cluster_lease`), and a pass of the namespace started meanwhile waits for it. A
lease store that does not answer is asked again, after a pause that doubles up to a
minute, each failure logged. As it is spawned, before it waits for the lease, the pass of
a call that names no key takes the namespace's mark, the instant of the newest such call
whose pass was spawned, and the pass of a call that names keys reads it; either writes
nothing when the mark names a call made after its own. A running pass reads the mark
before each page and stops when the pass of a later call that names no key took it. So a
pass of an earlier call spawned after such a later call's writes nothing, and one running
when such a later call's pass is spawned stops at its next page: that call and its pass
write the keys the earlier pass would still write, those past its bound once it is sent
again, as its `truncated` says. A call that names keys writes those alone, so its pass
takes no mark and stops no pass: a pass of an earlier call, of one that names keys or not,
that reaches the keys the later call names after the later call was made, whether running
then or spawned later, writes them by the earlier instant, and the later pass leaves them
as written since its call, until the later rollback is sent again once the earlier pass
has ended. The mark is a lease row no pass renews; a take replaces only the row it read,
and only when that row names no later call, and a take whose wait ends on a live mark of
an earlier call takes again, since that mark expires within a second. The keeper sweep
deletes the row an hour after it was taken: a pass that reads the mark more than an hour
after a later call's pass took it writes as the newest. It reads each name's keys with the
condition turned to the keys whose head it does not read (`LabelTerms.others`), a range of
keys at a time in key order: each range ends at the key 5,000 heads past the last one
read, of the named keys alone when the call names keys,
found on `loom.memory`'s key columns alone (`key_slices.slice_end`), and the read takes
that range's rows alone, so a pass reads each row of each name's history once. A range
with more change rows than the page of 5,000 holds goes on from the last row read.
`max_keys` does not bound the pass: it goes to the last key. It writes each key by its
history as its head stood when the call was made: a key whose head was written since is
left, whoever wrote it, since no stamp tells a rollback's write from another: a delete by
id and a supersede keep the `updated_at` they found. So what an earlier call's pass writes
between a later call's instant and the moment that call's pass takes the mark, and in the
page it is writing then, stays at the earlier instant: the later call's pass leaves those
keys, and the later rollback sent again once the earlier pass has ended returns them,
though nothing tells the caller when that is. A head's version comes from its writer's
clock, so a write made just after the call on a replica whose clock is behind can be
stamped within the call's bound and be rolled back, and a head written just before it on a
replica whose clock is ahead is left. Calls are ordered by the clock of the replica that
served each: a call served by a replica whose clock is ahead is ordered after those served
elsewhere within that skew, so their passes write nothing or stop at their next page. The
apply leaves a key whose head is no longer the one the page read, and its checks neither
leave nor count it (`namespace_rollback._unrefused`). A key whose version then is a delete
the caller reads is written as a tombstone of the head, under the head's label
(`rollback.plan_rollback`): that delete written again would be a row the caller reads at a
key the call did not count, and `memory.history` would list it a key the hidden head kept
from it. Their checks are the caller's keys' checks, made silently: a key a required suite
holds, a blacklist pattern matches or a deletion refuses is left as it is, and so is one
whose head only a person may change, and the others are written. The next range starts
past each key left, so none holds the pass at a page. No caller can be told which key to
take out, since the suite, the pattern or the protection judges a row it may not read. A
key that comes into the caller's reads is therefore counted as planned, whether or not its
write lands. A pattern that matches counts no hit, since whoever reads the blacklist reads
the hit count, also when it was added during the pass, and each value is checked against
the regex work budget alone, as a worker checks it, since no request waits on the pass. A
page that fails is logged and left, and the next page goes on; a failed read ends the
pass. None of it refuses or fails the call. A shutdown waits a few seconds for the passes
still running (`namespace_rollback.drain_passes`), then stops each one and logs its
namespace and instant: the next rollback of the namespace to that instant writes the keys
it left. A lease store that does not answer for longer than half the pass lease's TTL, 30
seconds, ends a running pass, which can no longer renew its lease (`LeaseLost`): it logs
and audits what it wrote as not completed, and the keys it had not reached, those the call
counted among them, stay as they are until the rollback is sent again. No log of the pass
counts the keys it wrote, and a pass that writes nothing or stops because the pass of a
later call that names no key was spawned logs that once, with the namespace and the
instant.

The audit row of the call counts the keys the caller sees change, so a rollback whose only
changes are keys it does not see change writes no audit row of the call. The pass audits
what it wrote and what its checks left on a `namespace.rollback` row of its own, with
`apart: true`, its counts, `left` (the keys a suite's hold, a pattern's match or a
deletion's refusal left as they were), `skipped_protected` (the keys whose heads turned
protected since its read) and `completed` (false when a page failed, a read failed, a read
of the mark was refused, the pass lost its lease, its wait for publication ran out, or the
pass of a later call that names no key or a shutdown stopped it), under the label of each
row it wrote, left or kept and of each head it wrote over, left or kept
(`audit_label.FIELD`). Each count is taken once its batch landed, so a batch a commit
refused and ran again counts its keys once. A pass that completed and counted no key,
written, left or kept protected, writes no row. One that did not complete and counted
none, whatever stopped it (the mark of a later call, before its first page or at one, its
wait for publication, a failed read, a failure of every page, a lost lease or a shutdown),
writes a row with every count 0 and `completed: false`, whose one label entry is of the
shadow with no label set (`audit_label.unread_entry`), which no label scope admits, so no
reader is served it, since what stopped it can turn on rows the caller may not read. Each
key it writes, leaves or keeps has a row the caller does not read among those, so
`audit_label.served` withholds the row from the caller and serves it only to a reader who
reads every one of them. The pass's writes are noted for no audit row of the request
(`audit_label.unnoted`). Under Postgres each revision it writes also leaves a
`memory.revision` audit row, labelled as the revision is and carrying the request's id, as
every rollback write does. The pass writes only over heads the caller does not read, and
each row it writes is one the caller does not read either, but for the version then of a
key that comes into its reads, which the call counted: the caller is served a
`memory.revision` row of the pass's writes, or listed one of them in `memory.history`,
only for such a key.

The change read leaves out a key whose head already holds what its version as of the
instant held: both deletes, or a head that holds every column of that version as a
reinstatement writes it, a mark that goes with a hold or an attestation and a marker a
carried version drops included (`rows.build_memory_version_row`). It puts the keys no plan
writes, one with no head or one born after the instant and deleted since, after the
others. So the same rollback sent again goes on from where the last one stopped, and
`truncated` clears once none of the caller's keys are left.

A rollback, a restore and a copy rule's copy over its own copy put a stored version back
under the id the shadow holds it by, under the label that version had, not the union a keyed
write stores. When that label leaves out an entry, a removal or an item of the head it
replaces there, or the head holds another id (`labels.links_wider`), the id's links to the
turns a capture stored beside a later version would reach readers the turns were not read
for, as [declassify](#declassify) describes. A label's items are those of its label set:
where the entries and removals do not decide and the two label sets differ, their items are
read (`labels.items_of_sets`), and a read that fails refuses the write. So the writer
retires the links before its write, where a retirement that fails writes nothing, and again
once the write was sent, for a capture's link written between the two
(`labels.links_retired`). A ClickHouse insert is sent from inside its fences, past every
refusal, and a Postgres commit that raised wrote nothing unless its answer was lost, so a
refusal before then records nothing; a failure of the second retirement, or a write sent and
not confirmed in, is recorded for the projection repair as [outcomes](#outcomes) describes.
A rollback batch whose write raised before it was sent, or whose Postgres commit was refused
with no answer lost, landed nothing and leaves each head as it was, so it writes back the
links its first retirement took (`namespace_rollback._links_kept`,
`apart_turns.restore_turn_links`): those of each live head the batch read whose id a
tombstone names under its key, and only while that tombstone is stored. It writes none while
an erasure of the org other than a session's is queued, running or due a retry, a person's
or a namespace's, whose reach takes the turns stored apart beside the rows it takes
(`conflict_resolver.under_erasure`, read after the tombstones, right before the insert, as
the link repair reads it), and those links stay retired: the erasure's delete of the links
or the turns does not reach a part inserted after it started, and its census counts what the
rows it deletes next name. Each is written live a second above its tombstone, the latest row
every reader and a merge keep, and the links written are then judged as a capture's are
(`evidence.unlink_moved`): a head written since that does not stand for the version the
batch read, or a memory deleted or erased since, has them retired again, and a writer's
second retirement sees them. A restoration whose read, insert or recheck fails leaves no
link known to stand, so the links to the turns it names are retired again
(`labels.retire_landed_rows` with `only`), or recorded for the repair where that fails too.
An insert sent and not answered may land after that retirement reads, so it is recorded for
the repair as well, as a write not confirmed in is: past
`projection_failures.LINKS_RETIRE_MARGIN_S` the repair retires every link of the ids written
by then, not only those to the turns the restoration named, so a capture's link to another
turn, written after the batch's first retirement and by the margin past the record, is
retired too. A write cancelled keeps its links retired, since no restoration starts; a
restoration started runs to its end, its recheck included, when the batch is cancelled
meanwhile (`shielded.to_its_end`). A restoration that fails is logged, and the write's own
error reaches the caller.
A restore retires per batch, around each batch's insert or commit, so a later batch's
refusal leaves the earlier batches' second retirements done. Links name a key and an id, not
an identity, and every head of the id under the key reads them. A link this build wrote
stands only while none of those heads, a deleted one included, reads it wider than the label
its turn was read under: the capture's recheck retires it otherwise, and each writer retires
it before storing a head that would. So a writer judges a row by the head of its id at the
row's identity, and a row with none there by every head of its id under its key at the other
identities, and keeps the links only beside a live head it reads them no wider than
(`labels.links_wider_than_heads`): a row written at another identity (a rebound agent, or a
kept row filed under its person) reads the links of the heads at the others. A deleted head
serves no reader, and one an older build stored may read the links wider than their turns'
label ([rolling upgrades](rolling-upgrades.md), the rule on a link of a fact stored apart),
so a row over a deleted head, or beside deleted heads alone, retires them: a restore or a
rollback that puts a deleted version back takes the turns its capture linked out of its
evidence. A restore reads the heads of every id it writes there once, in one read per
namespace (`snapshot_rows.ShadowHeads`), and keeps them as each batch lands, its rows
replacing the heads at their identities. It judges each batch on the heads it holds, and
reads them again for a row with no head at its identity that they keep, except in the batch
right after the first read: a capture may have revised a head at another identity since and
linked a turn, which its recheck judged before the row was there. Retiring on stale heads
takes evidence, not readers, so a row they retire reads nothing again. It retires the links
of an id the shadow holds no version of under the key: the memory retention window removes a
key's versions and leaves its links and turns, which no window reaches, and a write that
gave the key another id left them too, so those links have no label to be judged by. In a
shadow that holds none of the ids, as one the restore creates, the retirements read no link
and write nothing. Retirements, and the reads and judgements of heads behind them, depend on
versions the request may not be served, so they run as private work under the op's name. A
copy rule's copy holds its head on both authorities, and so does a rollback: a rollback of a
derived shadow always writes exactly (`namespace_rollback.leaves_out`), and a head written
since its read refuses its batch. A restore holds no key to the head it reads at a row's
identity: a capture's labelled revision whose version is below the restore's row's, and
which lands between that head read and the write, is overwritten with the older label,
judged against the head read before it, and its capture's recheck retires its link only when
it reads the restore's row. A restore draws its versions before it reads anything
(`namespace_snapshot`), so only a capture's version below the restore's is overwritten so,
as one drawn before the restore began, or later on a replica whose clock runs behind. No
writer holds a key to the heads at other identities it judges a row by: a restore's row with
no head at its identity, and memory.set's and a copy's that carry an id onto no head there;
a rollback always lands on its key's head, a deleted one included. A capture that revises
one of those heads after the writer read it (for a restore, after the read before the row's
batch) and rechecks its link before the row lands keeps a link the row may read wider, and a
head deleted after the read still keeps the links. `memory.copy_to` and
`memory.cross_promote` store a fresh id, which no link names. `memory.move` writes its
destination through `memory.set`, and its source's version with the source's label.

## Storing a labelled write

A write whose label names a namespace is stored in its target's shadow
(`labels.store_namespace`), with the label in its row: `input_namespaces` (the entries),
`label_set_id`, `reach_removed` and `derived_from_run` (`labels.label_columns`). The row's
search document and chunks carry `label_set_id` and `reach_removed`. Before the row,
`labels.record_write` stores what a reader needs to decide on it: the label set under the
shadow in `label_sets`, and each removal entry the target's summary lacks, or holds
cleared, in `label_removals`. Both are waited inserts (quorum, never buffered), or
Postgres rows under its memory authority. A set is inserted only when the shadow does not
hold it live: a sequentially consistent read checks first, and under Postgres the insert
reports whether it stored a row. A process remembers for an hour each set it stored or
found live, and each entry it stored while its copy of the summary holds it live, and
checks or writes none of them again in that time; an entry's estimate is never lowered. A
set or an entry made live again keeps what its row held but `removed` or `cleared`: when
it was first stored or counted, and by whom, under either authority. A
label set stored or made live again moves the org's `label_sets` watermark, and a removal
entry stored, made live again, or found live where this process's summary lacked it moves
the `label_removals` watermark, so every process reads the sets and the summary again.
Both inserts run to their end: when either fails the write is refused 503
`derivation_pending` and nothing of it is stored, and a set or an entry stored beside the
other's failure still moves its watermark, since the retry finds it live and stores
nothing. A set whose own insert failed moves it too, since the insert may have landed
before its answer was lost; an entry whose row was not stored only adds a predicate. A
write stores them once it is judged, right before its row: a `memory.set` or `memory.pin`
after its review, quota, precondition, blacklist and conflict check, a `knowledge.upsert`
once the write is judged and prepared, so a write refused by then leaves none. A write only
its commit refuses (a required suite, a deleted value) leaves them: a set no row carries
serves nothing, and an entry only adds a predicate.

Before either, `labels.record_write` (and `record_carried` and `record_removals` alike)
reads the incarnation of every namespace the label's entries and removal entries name, in
the statement that reads the target's (`namespace_labels.facts`). An entry whose
incarnation is not its name's current one refuses the write 503 `derivation_pending`
before anything of it is stored: its label was computed before an erasure of that name
moved the incarnation, so no reader would hold the row, and the erasure's
`label_reached.erase` step may already have read what the name reaches
([erasure](#erasure)). A label of person entries alone reads the target's incarnation
alone. A writer that stores the labels stored rows carry, an earlier incarnation's
included, stores them as they are: a restore and its reconcile
(`snapshot_rows.record_labels`, `restore_reconcile.record_carried_removals`) and a
declassify rewrite (`declassify._rewrite`), whose rows keep their entries.

A writer whose rows land long after its label was checked asks again right before their
insert. A capture whose turns are stored apart checks their label after its model call,
before their evidence rows (`labels.erased_since`), and its raw-turn chunks are checked
after the embedding call, before their insert, against the entries of their label set
(`labels.set_erased_since`), as a retry of a failed chunk write is: a turn's label that
moved stores no evidence row and no chunk and notes `projection_skipped`, and the retry
gives its failure up as `label_erased`. The chunks' set is read from this process's copy
of the shadow's live sets, or alone by id when the copy lacks it
(`namespace_labels.live_sets_by_id`). A set the shadow holds no more counts as moved: only
an erasure deletes a set from a shadow (one of the shadow's target, of a person the set's
entries name, or of the org), and no read serves a row of a deleted set. When the label
state cannot be read right before the insert, the turns stored apart are skipped for good
with `label state unread`, since an evidence row has no retry, and with no evidence ids
the capture stores none of their raw-turn chunks either; a chunk check that cannot read
it refuses retryable instead, so the capture records the failure and its retry stores the
chunks once the state reads. A source worker's `put_batch` stores each entry's
label state right before the bulk write stores its rows, past the page fetches and the
embedding call (`SourceBatch.before_store`), so a moved entry refuses the batch there with
nothing stored.

Everything else the write decides runs on the target: its key lock, blacklist, conflict
check, dedupe, policies and checks. The conflict check, dedupe and the pinned rows that
hold its key weigh a write against the rows of the readers of the label its row stores,
the computed label with the served version's added (`label_scope.beside_write`,
`set_commit._label_set_id`): an unlabelled row against the target's rows alone, and a
labelled one against those and the shadow rows of its own label set, so no write folds
into, duplicates or is refused by a row some of its readers cannot see, nor retires a row
of the set it computed with a row of another. The conflict check and dedupe weigh no
row that carries a removal entry whose rule lapsed, whether the writer holds the
entry (`LabelScope.lapsed_held`) or not: a reader of the target that does not hold it
is not served that row, but is served what the verdict leaves, the written row or its
absence, its `status`, `duplicate_of` and `conflict_with`, its receipt (which names
the verdict under the written row's label alone) and a peer's flag or evidence. While
the removals are unread, which entries lapsed is unknown, and no row that carries one
is weighed. The rows a Postgres commit's gap adds to a write's peers are judged the
same way (`pg_admission.absorb`), and so are a batch entry's keepers. Under Postgres
a labelled write's verdict is reached at the generations of both the target and the
shadow, and its commit judges both, so what either committed since is checked as
commits to a written namespace are (`write._verdict_generations`,
`pg_memory._judged_scopes`). The commit's gap checks judge its revisions under the
scope its peers are read under too (`pg_admission.peer_scope`), by the rule the peer
read judges a head by (`conflicts.admits_peer`), so a revision that scope leaves out,
near the write or not, is neither measured nor added to the peers. It sends the write
back only as a change to one of the verdict's peers, as the peer's delete does, and
the next verdict is reached without that peer. Such a revision still moves its
namespace's generation and counts toward the gap's length limit as every commit does:
the commit reads that namespace's gap where it would read none, a gap past the limit
has a `memory.set` read its peers anew and starts a `memory.bulk_set` over, and a wait
to measure a readable revision of the same key on ClickHouse's copy waits for its
search document too ([admission](./storage-authority.md#admission-under-concurrency)).
A `knowledge.upsert` is judged by the target's review rules and required suites, and
keeps the source tags the target's legal holds cover (`legal_holds.assert_tags_kept`
with `holds_of`). What would derive from the row in the target's own tables is not
written: a row in a shadow flags, retires and refines no row of the target, projects
no entity edge, stated relation or entity type, and runs no restate probe; the write
answers no `ontology_notes`, since it stores none of the facts they are about. Its
`refines` verdict keeps the shadow rows of its own label set alone, which it retires
in the shadow as any write does, one of higher standing aside, and with none of
them left the write is clear. Its `conflict` verdict is clear and flags no row
(`set_commit._within_shadow`), and so is a `refines` verdict that a row of higher standing
turned into one as it landed: that row stays live and its refusal is recorded. No shadow
row is ever flagged (`conflicts.mark_peers_conflicted`): no operation settles a pair
stored in a shadow, since `conflicts.resolve` reads its rows in the target, so both rows
stay served as they were written. The conflict resolver judges no shadow row, and a
labelled write leaves none owed a judgement: a shadow holds rows of several label sets
whose readers differ, and the resolver reads a row's cluster with no label set, so it
would judge one set's row against another's. A labelled write that merges into a target
row adds that row no evidence and links none of its relations or entity types to it, since
the row's readers may not read what the write was derived from. A revision of a row in a
shadow by `memory.update` or `memory.update_by_id` runs no same-key supersession and no
restate probe, as `memory.set` runs neither for a row it stores there: the shadow's name
reads rows of every label set stored there, and a target's row would retire or be flagged
for text its readers may not read.

A memory write versions its row over the head under the name it lands in, and reads,
compares and supersedes the key's versions under both names ([one current version per
key](#one-current-version-per-key)). A document stored in a shadow keeps its head and
effects there and takes the target's source claim; a `derived_from` entry that names no
namespace still names the target; a write that sends `replaces` is refused 422, and a
write the review would hold as a draft is refused 403 `review_required`, since no
reviewer of the target reads a draft stored apart. A labelled `memory.set` the review
rule would hold as a proposal, or that sends `proposed`, is refused 403
`review_required` for the same reason, and every other labelled write the rule covers is
refused so at its commit: a shadow has no rules of its own, and its rows answer to the
target's review rule, its [memory protection](security.md#memory-protection) and its
[required suites](regression-suites.md#every-write-of-a-memory-row). A document at the
address the caller is not served is written over as none, and the reply's
`chunks_superseded` counts none of its chunks. No index is built, and no method or
cluster kept, for a shadow: `state.write_build`, `write_method` and `write_slot` refuse
one, so no index or cluster holds its rows. A chunk write takes a copy row of a shadow's
chunk in its label set once every live process runs migration 508, and the chunk keeps
its own vector ([the shadow's copy](vector-index-methods.md#the-shadows-copy)). A
knowledge search that reads a target through its index, clusters or copy, whose
statements name no shadow, reads the target's readable shadow beside it
(`search._shadow_scan`): from the copy by the reader's label sets once the shadow's copy
is filled, by a scan of its chunks before, so each shadow chunk is ranked once. A search
under a narrowed audience leaves out the shadow of each namespace the audience cuts with
that namespace. A shadow counts as restricted (`authz.may_be_restricted`).

The reply names the target: `namespace` is the target, and `input_namespaces` lists the
namespaces the stored label names (empty for a write stored in its target, and for one that
stored no row: a merge, a restatement or a dry run).

A draft held in the target records the label its write computed before its claim, removals
and cited run, in the head columns (`label_scope.HEAD_COLUMNS`), joined with the removals
of the author's draft version it builds on, as a revision keeps those of the row it
replaces; `label_recorded` says what the columns hold, and a retry that stores nothing
keeps the label it records. Its publish (`knowledge.draft_decide`), which reads no label
scope, stores that label on the row as its author's direct `knowledge.upsert` of the text
over the row it builds on would (`drafts.publish_label`): in place of that row's label,
with the removals of a live row joined and none of a deleted one's, so the document
reaches the readers that write would reach and no others. It stores the label's removal
entries before the row (`labels.record_write`), since a build whose upkeep counts no draft
may clear one while the draft waits; the upkeep counts a draft's entries as it counts
every carrying row's (`label_sets.CARRYING_TABLES`). The publish's audit row carries the
row's label, and the audit row of a reject or of a publish of links alone the label a
publish would store over the address's row. A write that computes no label
(`knowledge.add`, an in-process writer) records none (`carried`), and its publish keeps
the label of the row it builds on, as that writer's own write does. A draft that records
no label, one a build that records none wrote, is refused 409 `draft_label_unknown`, since
the label its author held is not known, unless the live revision already holds it, which
answers `draft_live`. A reject still decides it, and its author's write of the same text
stores a version that records the label. The audit row of a reject of a draft that records
no label of its own (`carried`, or one a build that records none wrote) carries the
address's row's label alone, and leaves out the draft's hash where that label may lack a
removal the text was written under: always for a draft that records nothing, whose
author's label is not known, and for a `carried` draft once it is outdated, as it was
written over a revision the address no longer holds, whose label may carry a removal the
row there now lacks. A merge of `loom.documents` keeps a document's newest version alone,
so no read is sure to find that revision's row. The erasure of a label namespace takes
each draft with a version that carries its removal ([erasure](#erasure)).

#### A draft's own label

A draft is served by the label it records beside its address's newest row
(`drafts.label_served`): one that records its author's label (`computed`) only to a reader
that label admits, since its text holds what its author read, and that label holds the
removals of the row it was written over (`labels.revised`). One that records no label of
its own (`carried`, and `''` from a build that records none) is judged by the address's row
while the address still holds what it was written over (`drafts.holds_base`), which is
then that row; once it no longer does, the row there may lack a removal of the row it was
written over, so the draft is served only to a reader whose scope leaves out no row of its
namespace. A draft a reader is not served is not there for them: `knowledge.get` serves no
`draft`, `your_draft` or `drafts` entry of it, `knowledge.list` lists none of it and its
`has_open_draft` and `my_drafts` filters select no document by it, the counts of waiting
drafts (`document_drafts.open_counts`, the worklist, the review queue and the namespace
badges) and their listing (`open_rows`) leave it out, and `knowledge.draft_decide` answers
it as a missing draft, before it decides anything and again under the claim
(`drafts._hidden_from`), as it answers a draft at an address whose live row the reader is
not served; a publish's `outdated_drafts` names none of it. `code.draft_targets` and
`code.draft_doc` answer and decide by the code drafts the reader is served
(`code_drafts.code_draft_states`): a call at the inputs of another author's draft it is not
served, open or rejected, writes as at an address without that draft, and an address whose
newest row, a deleted one included, the reader is not served answers as one that holds
nothing, its live document too, as `knowledge.get` answers it and as the write, which runs
under the reader's label scope (`code_drafts.write_code_draft`), decides over it: the draft
builds on no revision, and the live document goes under the write's claim, unannounced,
when the draft is stored, before any review; a reject does not bring it back. Its
protection is judged so too, before any model is asked and by the write alike
(`code_drafts.refuse_protected`): a document the reader is not served, and the tombstone a
labelled write left at the address when it moved the document into the derived shadow
under a set the reader does not read, which carries that document's protection
(`writes.decided_head`), refuse no agent 423 and name no protector, outside a protected
prefix, under which the 423 names the prefix's setter as at an address that holds nothing.
Where a legal hold covers that document the call is refused 422 `row_key_held` before any
model is asked (`code_drafts.refuse_held`), as the write would refuse it. A scope that
cannot tell the documents the reader reads from those it does not refuses every call
before anything is read or a model asked, 503 `label_state_unavailable`
(`code_drafts.refuse_unjudged`), as it refuses the write. Under one that reads the shadow
short, the sets of the documents at the address are judged by their ids before any model
is asked (`code_drafts.judge_address`) and by the write (`writes.write_scope`), so a
document under the shadow's name there that the reader reads is not recorded for the
draft's publish to remove (`beside_version`). The checks before the write read the
target's own rows, which such a read hides none of, and where the reader is served no live
document there, `refuse_protected` also reads the shadow's row at the address, under the
scope judged there, to tell a tombstone a labelled write left from a deleted document
(`writes.decided_head`). Where those sets pass the item bounds, a one-path call is refused
and a tree passes the module over (`labels_past_bound_skipped`). The requester's own
drafts decide too, served or not, as its write builds on its own open draft and answers
its own last decision: a rerun at their inputs answers `unchanged` or `skipped` and writes
nothing, and an `unchanged` row names no draft the requester is not served. An index page
states no purpose from a draft the reader is not served (`purpose_lines`). Each statement
that lists or counts drafts leaves such a draft out itself (`document_drafts._served`,
`_RECORDED`), so it takes no place under a limit. `knowledge.get`'s read of one address's
drafts (`document_drafts.of_document`, at most 1,000) leaves them out the same way, an
outdated draft that records no label too, by the live heads ClickHouse holds, and the
request judges what it reads against the address's row it read (`GetReads.served_rows`). A
request that may leave a draft out holds its store figures back before it reads
(`request_work.withhold_store_parts_under`); a decision then reads the same rows for a
hidden draft as for an id no draft holds. A deleted row at the address is not judged by a
decision: its publish decides over it as the person's own write would
(`writes._publish_under_claim`). The counts a write charges its draft limits with, and the
drafts a write builds on or outdates, read every draft, as the write reads every row it
replaces.

### Reading a shadow

`namespace_labels.request_scope` adds each target's shadow to a read that names its
targets (`_with_shadows`): the shadow's label sets (`shadow_sets`, cached per shadow as
grants are, until the `label_sets` watermark moves) whose every entry the request holds
now, at the namespace's current incarnation (`label_scope.set_admitted`). The request
holds a namespace when the gate admits the request to it (`authz.row_reach`: its caller's
reach, its audience and the label settings; an answer it could not verify holds nothing).
The condition then reads `OR (namespace = '<shadow>' AND label_set_id IN [...])` inside
the target's group, and `key_sql` names the shadow beside the target; a statement beside
the rows that holds no label column, such as a chunk retirement, reads the shadow's name
too (`label_scope.read_names`). Past `SHADOW_IDS_BOUND_MAX` (1,000) readable sets, the
term reads the shadow's sets in a subquery of `label_sets` that applies the same rule, so
no statement binds an unbounded array. One read of the sets keeps at most `SETS_READ_MAX`
rows: the shadow it stopped in and every shadow after it are capped, and their terms read
the subquery. The process keeps the shadow it stopped in only when that shadow's own sets
filled the read, so a copy kept capped holds more sets than one read loads; a cut shadow
whose own sets did not fill the read, and every shadow after the cut, is read again by
the next request (`namespace_labels.shadow_sets`). A capped shadow with no set of it
loaded keeps its flag, and on ClickHouse its subquery term, as one with sets loaded does
(`namespace_labels._with_shadows`); with no set loaded the request is judged on no
namespace, so that term admits only the sets every entry of which is a person entry the
request holds. Under the Postgres memory authority, which keeps the sets in Postgres, no
subquery is built: the term binds the ids read, so a capped shadow serves only the sets
read. A read of the sets that fails serves no shadow row, keeps the removal part of the
scope and marks the scope `shadows_unread`, as a set naming a namespace whose gate answer
could not be verified does: a read serves the rows the scope holds, while an erasure's
plan refuses
([Erasure](#erasure)). Where the request checks items, to serve or to count them
([per-item entries](#per-item-entries)), either names no per-item count
(`left_out: null`): the sets left unread, or a set that carries items refused for want of
a verified answer, may hold rows no check judged. The shadow of a namespace the audience
cut keeps the count either way: no `include_per_item` serves its rows.

The document head readers that judge a shadow's heads by address
(`documents.label_hidden`, `revision_heads`, `known_uris`, `admitted_heads`) take the
scope of the shadow's target. Under the target's scope a row of the shadow is kept only
where the scope reads its set and the target's removals leave it in
(`label_scope.admits`), and a shadow that is not one of the scope's targets always has rows
left out (`LabelScope.leaves_out`). So these readers read each head's label columns and
entries, which a capped shadow's head is judged by, and answer a head the scope does not
keep as missing. Outside a request the target's scope is its plain filter, which reads no
set of the shadow, so there they answer every shadow head as missing.

The loader reads no label set of a reserved name and keys no removal by it, so a scope
built for a shadow's own name would keep every row the shadow holds, whatever set it
carries. In a request with a caller, `request_scope` reads a derived shadow's own name
among the names asked as the scope of its target, the one the request's memo holds,
narrowed to the shadow's rows (`label_scope.shadows_alone`, `LabelScope.shadows_only`)
unless the target is asked too. Such a read keeps a row of the shadow only where the
caller reads its set, as a set of no items, one whose items admit the caller or one read
on the caller's own rows, and the target's removals leave it in, and it keeps no row of
the target itself. A shadow's own shadow, under which no row is stored, reads no row. A
request with no caller (a worker, auth off) reads the plain filter of the names it asks, a
shadow's included, which keeps every row stored there.

So a read of rows under the name they are stored in, a shadow's own name included, keeps
the rows its caller reads: a read by id without `at_key` (`get_by_id`), as the re-read of
a decision under the lease of `memory.verify` and `stewardship.review`; a key read that
serves the row (`get_by_key`, `pg_memory.head_by_key`); a history read
(`history.list_history`), whose versions under a shadow's name are the shadow's alone; the
undo of `memory.apply_everywhere` (`_undo_tags`), which reads that history; and a read at
stored addresses, which takes the scope of their targets (`label_scope.where_stored`), so
each target is read with its readable shadow whichever name the addresses hold.

A read that must find a row whatever its caller reads takes the plain filter of the stored
name (`label_scope.every_row`) and no scope: a write's read of a key's head
(`get_by_key_for_write`, `pg_memory.head_by_key` with `for_write`). The recheck of a
delete (`handlers._strong_head`), in a request or in the delete-version worker, reads the
key's head under `every_row` of the name the deleted version is stored in, and judges it
by the request's scope of the target (the version delete below). A speaker erasure's end
of a derived row (`derived_erasure._head`) reads its head under `every_row` of the name it
is stored in too. A write that reads its own new row by id (`conflicts.apply_refines`, and
`standing.behind` for a successor it is not handed) passes its writer as `own_actor`, so
a labelled write finds its row in the shadow it is stored in whatever sets its caller
reads, and the peers of its own set retire behind it.

A namespace the caller reads and a narrowed audience does not is noted as cut by the
audience. A set of no items whose every entry the caller holds under no audience (each
such namespace at its current incarnation, and the person entries its reader holds,
`namespace_labels._caller_admit`) and the request does not is withheld by the audience
(`LabelScope.withhold`). A search counts their rows where it counts what the audience cut
([reading for an audience](sharing.md#reading-for-an-audience)), in the shadows of the
namespaces it reads and of those the audience cut: the first pass of an `all_mine`
`memory.search` reads them with the fact leg of its main vector search, and the vector leg
of the documents leg ranks them in one scan beside its page, each over those rows alone
(`label_scope.withheld_scope`: the withheld set ids under the removals the request leaves
out, and no row of a target itself). A documents search by words alone or by date runs no
vector leg, so its leg ranks them over the same rows in one statement beside its page, by
their score or their date (`search.audience_counted`); a fused search leaves them to its
vector leg. Those ranked at or above the page's last row are counted under
`withheld.label`: the rank key alone decides, so a row tied with the last row on its
distance, score or date counts whatever order breaks the tie on the page, as in the counts
of an answer's cut. The count is apart from that of the namespaces the audience cut, so
either stands when the other fails. A read for an audience serves no row of one user, and
no count covers those rows, so beside these reads the memory search asks in one statement
whether such a row lies in a namespace it reads or one the audience cut, and leaves the
leg partial when one does (`embeddings.holds_user_rows`). The statement reads the rows of
each namespace's scope and those of the sets the audience withheld there, under the
removals the request leaves out, so it never marks for a row its caller could not read: a
row of a set the caller does not read, or one carrying a removal the request leaves out,
marks nothing. A row of one user that carries a removal the caller holds and the audience
does not is left out too and goes uncounted, so the leg can read whole while the caller
could read such a row there. `memory.record.query` and `memory.record.history` count the
rows of the withheld sets too, with one statement beside their read that repeats its
conditions over those rows and over the records of one user, which a read for an audience
never serves (`record_query.build_audience_cost`, `history_audience_cost`): the query
counts the records updated no earlier than the last row of a full page, or every one of
its first `limit` when the page is shorter, and the history every version of the record. A
record of one user among them leaves the leg partial, as does a request whose scope leaves
out rows by their removals: it judges a record by its writer's memory row too, which no
count reads, so no count is sent. The count reads only sets the caller's own entries
admit, so it never counts a row its caller could not read. Each read that takes the scope
notes the shadow on the count open around it (`reach.note_label_withheld`), and the leg
reads partial for the audience until a count of that shadow ran
(`coverage_tally.labels_counted`). A list, a context pack section other than its knowledge
section, a search of one memory namespace, and a count that fails, runs past its wait or
finds no free pool slot leave the leg partial, never a zero; a search's count loads the
label scope first, so where no set is withheld it sends nothing and asks the pool for no
slot. A withheld set that carries items, whose lists were checked for no one, a shadow
with more withheld sets than `SHADOW_IDS_BOUND_MAX`, and a capped shadow cost rows no
count reads (`LabelScope.uncounted`), so every leg whose read takes the scope reads
partial. A facet count counts none of the withheld rows, and the summary of a narrowed
read states no `label` count, as it states no `audience` count.

A person entry is held by whom the request reads as, never through a grant
(`label_scope.entry_admitted`). `user:<p>` and every bot's form of it are held by P read as
with no audience or the audience `user:<p>`: P's own token or personal token, a delegation
for P, or a strict caller acting for P (an attribution caller reads as nobody). A bot form
`user:<p>/<bot>` is also held by that bot's request under the audience exactly `user:<p>`,
never under no audience, where the bot's answer could reach a group. That request must read
as nobody (the bot's own token) or as P: a delegation reads no further than its person, so
a bot acting for P1 under the audience `user:<p2>` holds none of P2's entries. The reader
is compared by login handle (`aliases.canonical_subject`), lower-cased; the bot by its run
family, which the memory plane's writer rules give the loader at boot
(`namespace_labels.install`). The subquery past the bound, and the term of a capped shadow,
apply the same rule. A person entry the caller holds and a narrowed audience does not, such
as a person's own rows when they read for a group, is noted as cut by the audience, as such
a namespace is.

An org-wide read never serves a shadow row, an org admin's included: a labelled row is
read through a read that names its target. A keyed memory read over a key the target and
its shadow both hold answers one row, a served one before a retired or proposed one and
then the newest, as a wildcard read picks it (`WILDCARD_KEY_ORDER`); `memory.get` and
`memory.bulk_get` pick the same row, under either authority, and `memory.related` picks
its source row the same way, under the same label condition (the sets the caller reads on
its own rows alone and the versions a publication request lets in included), leaving out a
row past its `expires_at` as `memory.get` does. `memory.lineage` of a memory never
promoted names the same row of those its scope reads with no requested version, and leaves
out a row past its `expires_at` too. A past-time read by key and `memory.history` judge
the key under each name apart, by its head, versions and bounds there
(`pg_memory.key_heads_by_name` reads the heads under the Postgres authority), and a read
by key picks across the names in the same order at the bound
(`app.past_time.judge_names`); where the head check does not serve the name of the row a
read by key serves now (`app.past_time.served_head`, which leaves out a deleted or expired
head while another is live), that name's answer stands, `pending`, `not_retained` or a key
that never existed, and `memory.history` lists none of the key's names. `memory.changes`
decides each key under each name the same way and picks the same version at each bound
(`past_time._changes`), so it lists and counts the key once, and a list at another time
names a key when its head under some name passes (`past_time.scope_reduction`).

A read at stored addresses builds its scope for the targets of the names it binds
(`label_scope.where_stored`): a search page's documents (`documents.page_documents`), a
document set's members, a listing's rows and their chunk counts (`list_rows_at`), a grep's
hit texts (`document_grep.grep_texts`), the chunks of a page read again at their keys and
the keys a search proves (`source_candidates.chunks`, `chunk_keys`), and the memory heads
read at their identities, such as those a code answer's path hint, a code read's lessons
and an instructions plan read (`code_links.path_hint_heads`, `heads_by_identity`,
`served_heads`). The addresses a decision sample admits its items at
(`documents.admitted_at`) are judged as `documents.known_uris` judges them, a shadow's head
under its target's scope. Each target's scope reads the target with its readable shadow,
whichever of the two names the addresses hold. The stored names bind the addresses and the
chunk retirements alone, so a row rewritten under a set the reader does not hold after the
legs admitted it, or one whose set the reader lost since its page was parked, answers as
missing, and a request whose label sets could not be read is served no shadow row.

The derived-from listing (`document_links.derived_sources`), the parse reports
(`document_parses.parse_coverage`, `over_budget` and the reads through `current_of_live`,
such as `warned` and `identical_bodies`) and the near-duplicate rule's check-off list
(`near_duplicates._checked_out`, which reads a document's own switch under the label
condition and its frontmatter in a record current for a document that condition keeps)
match a link, a parse record or a check-off flag to its own document by namespace and
address, never by address alone: the target and its shadow can each hold a document at one
address, and the reader may read only one of them. The same-text read counts the documents
holding a text by address: the target's and its shadow's at one address count once, and
take one place a section key. A place carries the namespace of the record that holds it,
the target's when both do, and the report names it from that record.

`knowledge.inspect` reads each listed document's anchors, open marks and links, and the
mark history of the one document a report names and the row that words its notes, under
the name that stores the row the report serves (`InspectDocument._stored_in`): a
person's kept document and the shared one at its address each show their own, and a
caller whose labels do not admit the shadow's row is served the target's and reads the
target's sections alone, with the statements of an address the shadow holds nothing at.
One shadow address holds in turn the documents of label sets a caller may not read: a
write over a document its writer is not served removes it and stores its own. So each
episode version of a shadow document carries the label set and removals of the document
version it describes (`mark_writes.write_wave`), and a history reads the shadow's episodes
under the caller's label condition, each judged on its newest version
(`document_marks.history_reads`): a reader is served the closed episodes of the document
versions it reads, and none of a document it is not served. An open mark of the document a
head replaced can stay at the address after it (that document's delete effects deferred,
or a writer who reads both labels rewrote it under another), and the head's wave may close
or carry it, or the wave that ends what that document left closes it before a writer it is
not served stores its own (`document_effects.end_left_behind`); until the head's parse
lands, a pass reads the anchors and sections of the document the head replaced, as it does
when the head's write stored its marks and failed before its parse. Such a version keeps
the label of the version the episode describes and sets `withheld`, which no reader's
condition admits: one of an episode whose newest stored version carries another label than
the head's or is withheld, one written while another text's parse is in force, one whose
open mark outlived its stored versions, and a new one raised from a parse of another text,
which takes the label of the version that parse was taken from, read from that version's
row or, once a merge took the row, from its chunks, and none when neither is stored
(`mark_writes._episode_label`). An open row carries no label, so a shadow's open marks are
read only where the row's episode is one the caller's condition admits on its newest
version and not withheld, in each statement that reads them
(`document_marks.served_open_rows`): a page's, the report's sources' and a confirm's
(`open_reads`), and a stale list's page, with each document's `since` and count, and its
`stale` filter (`stale_page`, `open_documents_term`). A page's read and a history read
hold the request's store figures back ([reading labelled rows](#reading-labelled-rows)). A
write plans over every open mark at its document's address, and its answer names only
those the condition admits: the read
its plans take selects the same condition as a column, in its one statement
(`document_marks.held_marks`), and the answer's `marks_cleared` and `marks_open`, and the
decision mark its `decisions` warnings are worded from, leave out the others
(`AnchorOutcome.without`), on every op that writes or deletes a document. A wave whose
route answers none (a move's, a restore's, a bulk delete's, and the one that ends what a
document its writer is not served left) reads the open marks without the condition and
plans over them all (`WriteContext.answers`). A part a head's own plan opens goes into no
open mark whose episode the head does not serve (`document_marks.foreign_marks`: its
newest stored version is withheld or carries another label, or none is stored): that mark
closes, `text_changed` for a code mark and `rebuilt` for a page's source mark, and the
part opens a new episode, which takes the head's label (`anchor_plan.plan_marks`,
`link_effects.LinkWave`). Such a source mark's parts otherwise close as any other's,
`rebuilt` when the page is built again from a source's live text and `source_dropped` when
the page drops the source, before a part that opens closes what is left of it; a return,
which opens nothing, takes its state there as in any other mark. The wave reads those
labels once (`WaveReads.foreign`), when the first of its plans that parses a text at a
shadow address holding open marks asks for them, or else the first shadow page holding a
source mark whose build opens a part, once the read of whether a live document replaces
the page finds none.
Inside a request, a wave that holds a shadow's document runs uncounted in it, from its
reads of the records and marks through its plans to their insert
(`ch.uncounted_in_request`), over copies of the request's memos and of those bound to its
principal (`context.uncounted_apart`): the read returns the marks the caller is not served
too, which decide what the plans read, and a close of one writes its rows with the labels
it reads, so none of it may add to the request's statements, bytes or `Server-Timing`, nor
leave a fact a later read of the request would skip a statement for. A check it could not
verify still marks the answer the server's. The effects of every wave on other documents,
a namespace's wave's too, run uncounted in the request the same way, over the same copies
(`document_effects._write_effects`): the reverse read returns the edges of every page
built from the wave's documents, in any namespace and in any derived shadow, and each page
it finds is claimed, read and written in an effect wave or left to the reconcile, so a
page the caller may not read would otherwise add statements, rows and bytes to the
request's `Server-Timing` and ledger row. The request's spans and metrics leave the
effects out too: the mark counters do not count the parts they raise and close. The
write's answer takes nothing from them. A move carries to where the document goes only
the open marks whose episode's newest version is not withheld and carries the document's
label (`anchoring.carry_code_state`), since each copy is a new episode there, which takes
the destination's label, served, as in a declassification's move to the target; the others
close `moved` with no copy. While the parse in force was taken from the document's text,
it carries those marks, the parse record, the anchor rows and the rests_on edges. A write
whose effects failed before its parse leaves the record, the repositories and scope it
names, the anchors, the decisions and the code and decision marks of the text before it,
which no parse where the document goes compares with: the move then carries only what does
not come from the text, the derived_from edges and the source mark (through the same label
check out of a shadow), ends the rests_on edges where the document was, closes the code
and decision marks `moved`, in a namespace as in a shadow, and tombstones the record and
the anchors there, and the destination's parse starts afresh. A carry out of a shadow, and
a restore's revive of what its delete closed at one (`anchoring.revive`), run uncounted in
their request too. An open mark carried through or raised from another text's parse, one
whose episode lost its stored versions, and one an earlier build opened, whose episode
carries no label, are served to no reader: a document whose open marks are all such is
stale to none, a confirm of its section answers `not_open` and leaves it open, a write's
answer does not name it, and a move does not carry it. No reader reads such an episode
again, open or closed, and a reach erasure of its label still finds it once its versions
merge. An open row and its episode are matched by key, not by version: an erasure's scrub
rewrites each table apart, at a version of its own
(`steps_living_documents._scrub_decision_parts`), so a match on versions would hide a
scrubbed mark from its readers. A replica that holds an open row's new version before the
episode version written with it judges the row by the episode's older version, so while it
lags, an open row carried while another text's parse is in force, whose new episode
version is withheld, is served by the older one, with that parse's section path. The heads
are read as a write reads its own, and the episodes' stored labels, the parses and the
versions' labels at sequential consistency. A target's episodes carry neither label column
and are never withheld, and its history reads them under the condition without the
shadows. An edge row holds no label column, so a history reads a shadow's live edges
alone, never its ended ones. A document's history takes the episodes the other name holds
when a write moved it between the two, and the target's ended edges when it moved from
there (`serving.in_history_of`), as its revisions do. It reads no open mark, parse record
or live edge under the other name (`marks_read.marks_for`'s `lent`): the document there is
deleted, so what is open there is what a failed, deferred or unpublished delete left, of a
document of a label the reader may not read. The notes are worded from the row stored
under that name when the condition admits it, by the target's review rules, and a code
document's redraft command names the target, in every reader's notes
(`text_owner.text_owner`). The live edges under the stored name are those every reader of
the document's links reads (`knowledge.get` among them), including what the write path
leaves there: a write over a document its writer is not served decides and stores its own
as over none, and ends what that document left at the address before it stores
(`document_effects.end_left_behind`), so the new document holds none of its marks or
edges; a removal that cannot finish, for a legal hold, for holds that cannot be read, or
for a head moved or not yet published (`writes._head_after_removing_unserved`), refuses
the write, which stores nothing above that document. A `knowledge.bulk_add` entry the
batch writes does the same (`writes._hidden_lineage_ended`), and a removal that cannot
finish refuses that entry alone, or the whole call for holds that cannot be read or an
unfinished erasure (`writes._head_stayed`).

`knowledge.links.audit` checks each sample's owner and ends as a links read checks them,
a labelled end in its target's shadow by the caller's label scope and an owner that
carries a removal the caller does not hold left out (`item_links_read.visible`). A sample
it leaves out is not answered, and `label` refuses it as a missing one. The answer's
counts (`labels`, `correct`, `incorrect`, `unlabelled`), the interval's bounds and
`labels_to_promote` take only the samples that check keeps, every live sample of the
version judged; one whose check could not verify counts for no caller and marks the
answer the server's. The walk over the samples, the checks and the reads of the counts
run as private work, so no `ch` or `pg` part of the request's `Server-Timing` and none of
its ledger row's statement figures move whether or not such a sample lies on the walk or
among the samples counted ([extractor audits](links.md#extractor-audits)). `serving` and
`verdict` are the exception: they count every label of the version, those of samples the
caller may not read too, since they set the authority the version's links serve at for
every reader. A label on such a sample can move those two fields and no other.
`knowledge.source.list` answers each extractor's `serving` alone, and an
`extractor_audit_due` worklist entry the verdict as its `state` (`undecided` or
`below_floor`) with a label that counts no label (`link_audits.due_label`): neither
answers a count, an interval or labels to promote, which would count every label of the
version, so such a label moves only what `serving` and `verdict` show there too.

A source profile's dry run (`knowledge.source.update` with `dry_run`) samples the stored
items the caller reads, checking each head as a links read checks it
(`item_links_read.visible`): an item whose head carries a removal the caller does not
hold, that a read of the namespace withholds or whose namespace the caller does not reach
is neither listed nor counted. Of a source whose items live in its namespace, one draw
holds the first 2,000 addresses in hash order and the checks read on past such items, 400
addresses at a time, until they keep 400 items the caller reads or the draw ends, so such
an item takes no place in the sample and the items listed and counted do not follow how
many hash ahead of them, unless more than 1,600 do. The draw and its checks run as
private work, so within that bound no `ch` or `pg` part of the request's `Server-Timing`
and none of its ledger row's statement figures move whether or not such an item is
drawn, beside the backfill count, which counts every live copy. The caller's link scope
and the home's withhold state are read whether or not the sample holds an item, so the
reply's `mirrored` flag and the `degraded` entries they note do not tell whether it held
one. The tags reads of a native withhold, the draw's and each slice's visibility
check's, still run over the draw, so the `source_withhold_unread` entry a failed one
notes follows it ([profiles and trust](links.md#profiles-and-trust)).

A source's exclusion list (`knowledge.source.exclude`) reads the copies of a source whose
copies live in its namespace under the caller's label scope, its store figures held back
first (`request_work.scope_and_withhold`). A copy that carries a removal entry the caller
does not hold answers as an address with no copy: the op refuses it with 422
`VALIDATION_FAILED`, reason `not_a_copy`, as one that holds nothing, lists nothing and
retires nothing (`sources.copies_named` with `scope`). Of an email thread named by a
part the caller reads, the parts the scope leaves out are neither retired nor named in
the answer, and a first part it leaves out lends the entry no title and the call no other
part (`source_retirements.copies_whole` with `scope`, through `documents.label_hidden`);
the source's next claim retires those parts. The list is shown to every reader of the
namespace, so a copy that carries a label column, which a reader that does not hold its
entry is not served, is listed by its address alone, with no title and no upstream id, as
a mirrored copy is. A claim names no upstream id for such an entry, so an assigned
source's worker fetches and uploads that document each turn and is answered `unchanged`
([document sources](document-sources.md#a-sources-exclusion-list)).

A `document` rule of a source whose copies live in its namespace
(`knowledge.source.set_rules`) resolves its address under the caller's label scope, its
store figures held back first: a copy whose newest row the scope leaves out is no
document, so the rule is refused with 422 `BAD_CONFIG`, reason `unknown_document`, with
the message, statements and figures of a rule on an address that holds nothing, before
any copy is counted, sampled or deleted (`sources.document_addresses_in` with `scope`,
through `documents.label_hidden`). Every later read of the call is at an address the
caller reads ([exclusion rules](source-governance.md#exclusion-rules)).

A removal request (`knowledge.reports.request_removal`) resolves a document target the
same way (`sources.document_address` with `scope`): a form the caller's scope leaves out
holds nothing, so a message link whose thread the caller does not read names its
channel-day, as when no thread is stored, and the request is filed or refused as on that
day ([removal requests](knowledge-reports.md#removal-requests)).

A labelled write over a document of the namespace stores it in the derived shadow and
leaves a tombstone under the namespace that carries no label. Judged by its removal
entries alone, that tombstone is a deleted document in its restore window, which would
tell a reader who does not read the shadow row's set that the address holds a document.
The live row in the shadow outranks it, as a keyed read judges a key
(`label_scope.judged_rows`). So the following reads, which answer from a deleted head,
judge an address by its newest row there and by its rows under both names, and leave it
out when either judgement hides it (`documents.label_hidden` with `deleted_heads`): a
`document` rule's address and a removal request's link
(`sources.document_addresses_in`), `knowledge.source.locate`'s heads, the addresses a
report's targets and a worklist know (`documents.known_uris`), the facts a decision's
other documents are counted by (`document_state.admitted_head_facts`), a held item's
release or purge, a links read's replacers, the email thread parts an exclusion
retires, a legal hold's document targets (`legal_holds._hidden_targets`,
`sources.judged_document_addresses`) and a hold's page of documents and its counts per
source (`documents.deleted_heads_and`, in the statement). For such a reader a form whose
document was moved holds nothing, as a form that never held one, and a link moves on to
its next form. A reader of the set still finds the tombstone. A person's kept version the
reader does not read decides nothing, as a restore judges it: a shared document deleted
beside another person's kept version is still a deleted document to that reader, as when
no one kept a version. Each of those reads sends the label read under the namespace and
under its shadow whatever the addresses hold, the shadow's uncounted in the request. In
an org that holds no labelled row no shadow row can outrank a tombstone: such a read
sends neither while the scope leaves no row of the namespace out, and the namespace's
alone while it leaves rows out. A read of live heads alone needs none of this: the
tombstone serves it nothing.

Three more reads judge a deleted head across both names the same way, each by its own
path. `knowledge.get` with `include_superseded`, at a past time too
(`source_claims.served_document`), and the heads `source_claims.served_heads` serves with
deleted ones, such as a run's served passages (`past_time.passages_as_served`), read the
address under the namespace and under its shadow whatever the scope reads there, and serve
the row the address is judged by when the scope admits it (`source_claims.judged_head`,
which a restore judges by too): a tombstone that a live or newer row under the other name
outranks answers as an address that holds nothing, at every time. In an org that holds no
labelled row, and for a reserved name, they read the shadow only where the scope reads a
set of it, as a read of live documents does. `knowledge.list` with `include_superseded`,
by time and by folder (`documents.list_with_chunk_counts`, `directory_entries`), lists a
deleted row only where its address is judged by it, in the statement that reads the page
(`documents._judged_sql`, which the deleted list judges by too): each namespace's
addresses are judged apart, and a hidden tombstone takes no place on the page, moves no
cursor and counts under no folder prefix. The request holds its store figures back by the
scope and the org first. In an org that holds no labelled row the statement carries no
such term. A decision sample's item check (`documents.admitted_at`) judges each address as
`documents.known_uris` does, so an item whose document was moved out of the caller's reach
is counted in `hidden_items`. The stale list's `stale_since` page takes its addresses from
open marks (`document_marks.stale_page`), and the marks the moved document held under the
namespace stay open until the delete's effects close them, which a failed wave leaves to
the reconcile worker. In an org that may hold a labelled row the page judges those
addresses the same way, over the shadow's addresses that hold a mark the page keeps,
whatever the scope reads. A scope that leaves rows out judges in its read of the documents
at the marked addresses (`documents.judged_and`). The plain filter admits marks without
reading their documents: it leaves out the namespace's marked addresses whose deleted row
the judgement would not keep (`documents.outranked_and`), reading the rows of both names
only at the shadow's addresses of those marks, so a marked address with no document row
keeps its place. Such a tombstone takes no place on the page and moves no cursor for any
caller. A document filter on the page judges the same with `include_superseded`
(`documents.documents_term`), bounded by the list's address filter, and keeps no deleted
document without. A reader of the set is served the moved document where the shadow holds
an open mark of it that the reader is served, as the list by time serves it.

The writes and deletes of an address judge such a tombstone the same way. Where the caller
is served no live document at the address, `knowledge.delete`, `knowledge.bulk_delete`,
`knowledge.add`, `knowledge.upsert` and each `knowledge.bulk_add` entry send that label
read whatever the address holds (`documents.moved_away`), and a tombstone whose moved row
the caller does not read is a head it is not served. The delete answers, counts and files
as at an address that holds nothing: the tombstone, the chunks left below it and its
dataset snapshots stay. The write carries none of the tombstone's state, such as its
original or its links, and answers as over no document, but for the rules it keeps at
every hidden document: its revision is numbered past the tombstone; a write that drops a
source tag the tombstone carries which a hold of the target covers is refused 422
`row_key_held`; and a single write, which removes the moved document as private work, is
refused 422 `row_key_held` where a hold of the target covers that document, by its address
or its own source tags (`writes._other_name_held`); at an empty address the same write
lands. So a `knowledge.bulk_add` call reads the target's holds before its claims and again
under them, as a single write does, whenever the target may hold such a tombstone
(`documents.judges_deleted_heads`, decided by the org's labels and no row), whatever its
addresses hold. The legal hold check of a delete reads such a tombstone as none, so a hold
on a source it carries refuses no delete its caller is not served. Whenever the target's
holds name a source, that check sends the label read for every address the delete names,
whatever each holds, before the claim. Under the claim the check runs again only for an
address whose served document is stored in the shadow, and the delete sends the label read
again for the addresses where its caller is served no live document. As at any address
that holds a hidden document, a delete, single or bulk, and a single write still remove the
moved document as private work; a bulk write reads the namespace alone and leaves it.
`knowledge.inspect` leaves such a tombstone out of its one-document read, its deleted
count and earlier revisions, its retired versions and the longer addresses it names,
leaves the chunks left live below it out of its chunk totals, and reads its source's jobs
as those of a source with no document that no write replaced (`documents.moved_and`, the
judged-rows rule as a term of the read), and `namespace.tune` reads the sources whose
format no extractor takes through the same term. Both hold the request's store figures
back first in an org that may hold a labelled row, since the term reads the shadow's rows
whatever label they carry. A reader of the set is answered as before, and an org that
holds no labelled row sends none of these reads. The job reads judge a source by the one
document row its caller is served at the address, the newest live one, else the newest
deleted one (`inspect._per_source`), so a source counts once for a caller who reads a row
under both names there: a reader of the set, who reads the tombstone and the moved row,
and a person who reads their kept version beside the shared document.

Under the Postgres authority the two rows of a move reach ClickHouse apart: when the
write's own publication fails, the tombstone's can land first, and the moved row waits
for the delivery worker. Until it lands, the term also leaves the tombstone out where the
writes' judgement finds the address empty: `documents.moved_away`, which reads the
committed heads beside ClickHouse's rows, run over the addresses whose head under the
derived shadow is owed to ClickHouse (`documents._moved_unpublished`, reading at most
`documents.MAX_SHADOW_OWED` of them, 1,000, with `documents.heads_owed_in`, or for the
report of one document the head at its address, `documents.heads_owed_at`). Past that
bound every read of the request that takes the term fails with `ShadowOwedTooMany`, as a
speaker erasure stops at the same bound: a part of the owed heads could leave a moved
document's tombstone counted. The lists that keep deleted documents (`knowledge.list`
with `include_superseded`, by time and by folder, with `deleted_only`, and the stale
list's page in the `stale_since` order, which judges a deleted document whatever it is
asked), a legal hold's page of documents (`knowledge.legal_hold.get` with `documents`,
`waiting_only` or `if_removed`, for a caller who may not read every row of the
namespace) and its counts per source (`documents_on_hold` in `knowledge.source.list` and
`knowledge.source.inspect`) leave such a tombstone out the same way, in the statement
that reads the page (`documents._moved_in`, through `documents.judged_and` and
`documents.outranked_and` for the lists), so it takes no place on a page, moves no
cursor and counts under no folder prefix, as once the moved row lands. They read the
owed heads of the shadows of every namespace they list in one statement
(`documents.heads_owed_among`), and the bound is over them all, once a request: a list
of many namespaces reads no more owed heads, and binds no more addresses, than a list of
one. Parked deliveries count among the owed heads and are not retried on their own, so
more than 1,000 of them refuse those reads until an operator retries or removes them, as
the [Postgres operations](../operations/postgres.md#what-the-boot-checks) page describes
(`postgres.parked_knowledge_deliveries` counts them). The addresses found are bound as
two lists whatever the number of namespaces, the addresses and the keys of the
(namespace, address) pairs, each in as many parameters as it takes
(`ch_params.array_unfolded`) and narrowed as the read is, so a backlog of the shadows'
publication stays within what one form field carries and a read of a few addresses reads
no other's rows. Under the ClickHouse authority a write lands before it answers, so no
moved row waits and the term binds no list: the deployment decides it, never a row. The
read runs once a request, as private work, since which addresses it judges follows the
shadow's heads whatever label they carry. When the authority does not answer it, or
another read of the request found it not answering first
(`documents.authority_unanswered`, which `knowledge.inspect` calls when its read of the
namespace's commits, its job comparison or its listing check finds Postgres not
answering), every later read of the request that has no list yet fails with an error of
that class, without asking the authority again. `knowledge.inspect` names each such
section in `skipped`, with `ShadowOwedTooMany` past the bound; a list or a hold's page
of documents answers 503, with `reason: "shadow_owed_too_many"` past the bound; and a
hold's counts per source are left out and noted in `degraded` (`hold_counts_unread`)
either way. The request's duration and its failure path still follow whether owed heads
of the shadow exist, as `_confirm`'s reads do: a busy pool there adds `skipped` entries,
and a ClickHouse store that is down fails the request. Past the bound, the failed
sections and the refused lists tell that more than 1,000 of the shadows' heads wait,
whatever label they carry. While the tombstone's own commit waits on its publication,
the reads count the document the move replaced as live, as after any delete not yet
published, and `skipped` counts that commit. A reader of the set counts and lists the
tombstone as deleted while the moved row waits, with nothing in `skipped`, which counts
the commits of the namespace and none of its derived shadow's.

A legal hold op loads the caller's label scope of its namespace before it reads a
document or writes, its store figures held back first where the org may hold a labelled
row. For a caller whose scope leaves rows of the namespace out, a document target is
taken as every address it may name a document by (`sources.document_address_forms`: the
value as typed, then its other forms), read from the text and the namespace's Slack team
ids alone, so no document is read to take it and a copy the caller does not read is
held; a value the hold names adds the forms it lacks. A removed value, or one in get's
`if_removed`, is that target alone when the hold names it, and otherwise each of its
forms the hold names that no kept target's forms give, read the same way. Such a
caller's hold answers carry no count ([legal hold counts](#legal-hold-counts)), and a
document target's title is read as the caller is served its head, so a hidden copy
answers as an address that holds nothing. Only a caller whose scope leaves no row of the
namespace out and vouches for its shadow has a link taken as the one address it resolves
to, and is refused a value that names no document with `unknown_document`. An address
whose document a labelled write moved into the derived shadow under a set that caller
does not read holds nothing for them, though the move left a tombstone under the
namespace: the value is refused as one at an empty address and a link moves on to its
next form, in a placement, an added or removed target and get's `if_removed`. A document
target of a hold whose counts the caller is not answered is judged the same way for its
title. Each of those reads sends the label read under the namespace and its shadow
whatever the addresses hold; a caller who reads every row of the namespace and its
shadow, a request with no caller and an org that holds no labelled row send neither. A
caller whose scope cannot tell which rows of the shadow it reads
(`label_scope.sets_unvouched`: `shadows_unread`, `items_unchecked` or `items_past_bound`;
or a capped shadow with no `admit`) has a document target taken as every address it may
name, as a caller whose scope leaves rows of the namespace out does ([who sees a
hold](legal-holds.md#who-sees-a-hold)).

A read that adds a served row's trust, review or date fields from its key's current head
reads that head under the request's condition (`reads.guidance_heads` and
`reads.row_dates`, `pg_memory.guidance_heads_in` under the Postgres authority): the scope
of the targets of the names the heads are stored under (`label_scope.where_stored`), on the
rules of `loom.memory` (the sets read on the request's own rows alone included) and with no
version an open publication request lets in, which no search serves. A key holds one head
in a shadow, so a version written there under a set the request does not read replaces the
version that was served. That version lends the row no origin, confirmation, attestation,
review state, stage, writer or date: the key answers as one with no head, with the same
fields, in the same statement.

`memory.timeline` and `memory.related` read their decisions' trust fields this way, and so
does every decision trust read that lacks the head's columns, a search hit's, a
`context.pack` section's and a `conflicts.list` row's among them. `memory.timeline`,
`memory.related`, search, `context.pack`, `conflicts.list`, `namespace.worklist` and
`memory.evidence`, the row it finds under an open user or session axis included, key each
such row by the name it is stored under, a shadow's included, so the head they read is that
of the row served. A decision's edges, re-derivations and active record are stored under its
namespace's key whichever name holds its row, and are read there
(`decision_trust._stored_key`), as `decision.review` reads them (`decision_review._key_of`),
the record under the namespace's label scope. A decision's people and its people lead come
from that record, and a person's kept version, its person's own, waits for no review kind
(`decision_trust._kept`). A live row under each name takes its edges, re-derivations and
record, save one that waits for its shared row: a kept version, or a row in the shadow that
carries no label entries, as a listed row does, which takes them only as one head read finds
(`decision_trust._shared_served`, at most one per trust call, made when it reads the lineage
or record of such a row, a read of the people fields alone included). A kept version takes
them only while the request is served the shared row beside it, the live head of its id at
its identity in the namespace: the record found at a key and writer is that writer's live
row's, whatever its id, and a later revision of the shared row adds its evidence's removals,
which the kept version does not carry. So a kept version beside a shared row of another id,
or one the request may not read, takes none of its lineage, people or lead, as one beside no
shared row, and its record serves no address lookup (`decision_trust._records_round`). Its
edges and re-derivations are read beside that head read, whatever it finds, and dropped when
it does not take them, before any read that follows from an edge
(`decision_trust._lineage_round`): that round sends the same statements whether the shared
row is served, hidden or absent, and the call sends the same statements for a hidden shared
row as for an absent one. A row that carries no label entries is told by its own head in the
same read: a labelled shared version, not kept, takes the lineage and record as its own.
Its review records are kept by the name the row is stored under and its id, in a table that
holds no label, while a row key in a shadow holds the versions of one label set after
another (a person's kept version, then their labelled revision of it, which a share or a
relabel writes with the same text). So each record names the version it was made on
(`reviewed_version`), and a row stored in a shadow folds only the records made on the
version it was served or on one of its versions the request's label scope admits, tested in
the statement that reads them, so the per-decision cap counts no other
(`decision_reviews.records_of` with `apart`). Each is matched on the record's row key too:
a person's kept version keeps the shared row's id at its own row key, so a version number
one key holds admits no record of the other. A request holder, who reads no history, folds
those of the version it is served alone, and a record an older build stored names no version
and folds for no such row. A review's own answer folds the same records
(`decision_review._reread` with `served`), and `decision.review`, `memory.verify` and
`stewardship.review` decide a repeat on them (`decision_review._answered`), so a record no
answer folds leaves the caller's action to store its own. The attestation columns are served
to every reader of the row, so they are projected from the records every reader of it reads,
whoever asks: those made on the version written over or on a version of its row key under
that version's label set that carries no removal entry that version does not, since a reader
holds each entry of the version they read (`decision_reviews.records_of` with `head_set`,
`decision_review._head_set_records`). That holds for `decision_review.sync_projection`,
which a review's convergence and the review leg run, for `memory.verify`, which writes the
projection of `decision_review.on_verify`'s plan through `verify.write_attestation`, and for
the leg's check of them. A confirm on a person's kept version before a share or relabel of
the same text, one on a version carrying a removal entry the row does not, one on another
row key of the id and one that names no version write no name into the `verified_by` of the
shared revision. The check that refuses records ending a person's own verification of a
protected decision (423) folds the same records. A confirm is both offered and judged a
repeat over the records the answer folds that the projection folds too
(`decision_review._Answered.head_set`), so a person whose own confirm stands only on their
kept version, which they read, records one on the version they confirm. Nor is a
confirmation folded from the row's attestation columns alone a repeat: where only a record
the answer does not fold explains those columns (an older build's, or one on a kept version
a share or relabel carried them from), the answer adopts a confirmation its read holds no
record of, and its actor's confirm records anew, while their withdraw takes back the record
behind it. The review queue folds the same records: where the request reads a shadow, it
reads them once its heads name the version of each row it serves
(`review_queue._stored_records`), and otherwise beside its heads
(`review_queue._heads_and_records`); its page statements count a record of a row stored in a
shadow toward a filter, the marked view or a count only where made at that row's key on a
version the request reads (`store.review_queue._counted`). The reads behind a review's own
writes other than its repeats and its projection read every record of the id: the upgrade
record a review stores for an attestation no record explains, the record a withdraw takes
back (`own_standing`), which can be the caller's own on a version they no longer read, or
else, where a withdraw no answer folds already took that record back, the record of theirs
the answer folds (`decision_review._own_to_withdraw`). On a rejected decision anyone's
withdraw takes back their own mark, and only a namespace admin's takes another person's, the
standing mark among the records the answer folds: a mark the admin cannot read is never its
target. A withdraw reopens the decision only where no other mark stands among every record
(`decision_review._reopens_now`), so a newer mark the caller cannot read stays and keeps it
`rejected`. A withdraw sent again answers whether it reopened the decision from the version
its record was made on, read under the caller's label scope, in the history or, under the
Postgres memory authority, in the journal while its publication is owed
(`decision_review._reopened_by`). Those reads also take the next record's `at`, the status
and the edges a review converges, but not whether a confirmation stands to clear
(`review_state.stands_at`, which decides the `cleared` record of a revoke or of a steward's
correction request or request for evidence, and `memory.verify`'s answer to a revoke): that
is decided on the records the answer folds. Past the record limit among every record of the
id, a review of a row stored in a shadow folds the records every reader of the row reads in
place of every record, for those writes too, and the review leg checks and converges it over
the same records (`decision_review._stored`, `decision_review._repair_pairs`); neither
reopens the decision or moves an edge of it back to live there, since a mark only every
record shows may hold it rejected. The review is refused `review_history_full` past the
limit among the records its caller reads, which hold those, and past it among every record
only where it is a withdraw that would reopen the decision (`decision_review._dispatch`),
which fails closed. Its status there moves only towards `rejected`. Those two reads are sent
beside the read of every record whatever it holds, so the record reads a review sends depend
on no record its caller does not read. The trust read answers by id, and one id can name
two stored rows on a page: a person's kept version beside the shared row, which keeps that
row's id, and a copy a namespace restored into itself under another agent holds beside its
original. So every page read of trust fields (`memory.list`, search, the rows
`context.pack` lists, `memory.for_file`, `memory.stack` and the others) reads one call for
a page whose ids each name one stored row, plus one for each further stored row of an id,
by its name and writer, side by side, each within the page's bound
(`decision_trust.trust_by_row`): each row takes the fields a read of it alone answers. A
row read without the head's columns, as a `conflicts.list` row is, has its records read
beside its head, with its own version, and again with its head's only when the head is
another version. `conflicts.list` fetches each row's value by its name, id and version: each
takes its own value, review records, attestation and confirmation. Search reads its
guidance, review and taken-up checks and its date window this way too, and a fresh search
drops a hit whose head it cannot read, as it drops one whose head is gone. The other readers
of those heads read them under the condition as well: the marker check of
`memory.instructions_sync` and the decisions a links read resolves as ends.

`memory.for_file` and `memory.stack` serve the holder of an open publication request the
version it lets in, so the head check of their rows under the Postgres authority
(`for_file.current_file_rows`) lets in what their read let in, and a requested version
keeps its row. Their rows carry every column a decision's trust fields are folded from, so
the trust read reads no head beside them.

A parked search page tests each row on its head under the reading caller's condition, so
its label test reads every head and judges each with `admits`, with no requested version,
as a fresh search reads its heads (`reads.judged_heads`): a row whose head the condition
leaves out is withheld and not served.

A reply names the target wherever it would name the shadow (`label_scope.present_answer`,
applied by the transport once the read is recorded): a `namespace`, the namespace of a
reference such as `memory:<target>/<key>`, a name in text the server composed, a key of a
count by namespace. What a row's writer wrote is sent as written: its stored text
(`value`, `content`, `title`, `description`) and the clips of it a reply carries
(`content_excerpt`, `excerpt`, `span`, `section`), the identifiers it chose (a field
whose name ends in `key`, `uri` or `path`, their plurals, or `tags`), and a name after a
`/`, which is a segment of a key, a URI or a path. So a follow-up call with a key or a URI
that spells the shadow finds the row. Two values a target and its shadow both hold under
one key merge: counts add, flags join, lists join and mappings merge; for any other pair
the target's value is kept.
The stored rows keep the shadow, so the read's record and receipts tell a shadow row from a
target row, and a follow-up call that names the target reads the same row.

A read beside a served row reads under the namespace that row is stored in, or under its
target for what only the target holds. A search's reinforcement and the instructions'
order give each row the folded count of its own memory under the name it is stored in
(`reinforcement._own_fold`, above, and `instructions_plan._read_helped`), a row of the
derived shadow included. `include_usage` gives a hit the largest folded count among the
copies of its key the read serves (`payload._folded_by_key`). None gives a count written
for a copy the read does not serve, so another label set's writer of the key raises no hit.
`with_entity_types` types a shadow row from the target's vote under the request's scope
(`handlers._read_entity_types`): the shadow registers no type.

The search trace log records the hits each search served, whoever asked: each key of
`returned_keys` and, at the same place of `returned_rows`, the row its hit came from, the
namespace that row is stored in (a labelled row's derived shadow) and the memory's id, the
id '' where the hit names no memory row and the namespace '' where the search read none
(`search_types.trace_row`). Each read of the log judges the hits through one rule
(`key_holders.trace_hits_read`) that `memory.search_trace_log`, `run.get`, `run.complete`
and `memory.outcome_run` share:

- a hit of a row stored in a namespace other than the one the trace row is filed under and
  its shadow (one an `all_mine` search logged under the namespace it addressed, or a
  promoted copy's) is not served;
- a hit whose row the trace names by its id, of a memory key or of `observation:<key>` (the
  row it quotes), is served while the request's scope reads that row, live or deleted, and
  every other row of that id at the key there (`reads.rows_read`), whatever it reads of the
  other rows at the key;
- any other hit names no row: a chunk, a session digest, an entity summary, a computed hit
  (`derived_aggregate`, `temporal_diff`), a memory or current-state hit whose row's head
  the search did not find or could not read, each hit of a trace row logged before
  `returned_rows` existed or whose rows do not match its keys one for one
  ([rolling upgrades](rolling-upgrades.md)), and each recalled key a run's row stores. Such
  a hit is served only to a request whose scope hides no row of the namespace and its
  shadow (`label_scope.keeps_every_row`): no removal it does not hold, or could not read or
  verify, applies; the shadow's label sets were read whole; and it reads each of them on
  every writer's rows under any mode, none carrying items and none read on its own rows
  alone. A scope with no caller (a worker, auth off) reads no shadow row, so the checks
  below serve it such a hit only while the shadow holds no live set and no row. Any other
  request is served no such hit, whichever rows are stored at its key, and none of their
  reads run. To a request whose scope hides none, such a hit is served while the scope
  reads every row its key could mean, live or deleted, under the namespace the trace names
  for it, else under the namespace and its shadow:
  - a memory key, or the key `observation:<key>` quotes: a row is stored at the key, or
    the namespace holds a live shared copy there that the request's read scope reads (a
    copy promoted under another key holds no `loom.memory` row at its own;
    `key_holders._shared_copies`), and the scope reads each row stored there
    (`reads.hidden_keys`, its `whole`). A copy carries no label and lies under no user or
    session, so every read scope of the namespace reads it but one narrowed to a user or
    a session;
  - `summary:<session>`: the scope reads every row stored at the key, and is served the
    session's latest digest (`link_ends.withheld_digests`) or a live row holds the key;
  - `entity_summary:<entity>`: a summary of the entity is stored, and the scope reads each
    (`reads.read_entity_summaries`, under the condition the entity summary leg renders);
  - a chunk's id (`chunk:<session>:<index>`): a chunk is stored there, the scope reads each
    (`reads.read_chunks`, under the condition the chunk leg renders for `memory_chunks`),
    and each follows the row it was cut from, as an evidence export judges a chunk
    (`key_holders.ChunkParents`): that row's key is not hidden, and no row of the chunk's
    writer at that key is left out (`withheld_writer_keys`). A chunk cut from no memory
    row, a transcript's, is judged by its own label columns;
  - a computed hit's key, figured from several rows: the scope reads every row stored at
    the key, if any.

  With nothing hidden, these reads tell only whether a memory key's rows or shared copy, a
  chunk's or an entity summary's rows are still stored; a digest's and a computed hit's
  key need none. The scope judges the shadow's sets by the copy this replica cached, which
  may predate a set another replica stored since, whose rows the scope reads as hidden. So
  after those reads the shadow's live sets are read again, past the copy and sequentially
  consistent (`namespace_labels.live_set_ids`): a set is stored before its rows, so the
  sets read then hold the set of every live set's row the reads found, and when the scope
  does not read each of them, or the shadow holds more sets than one read lists, no such
  hit is served. That read runs whenever a hit is judged by its name, which follows the
  hits the row lists and the request's scope alone, never the rows stored. A row can also
  carry a set no longer stored: a user erasure takes the sets that hold the user's person
  entry and leaves the rows that carry them ([the request
  ledger](#the-request-ledger-of-labelled-rows)), and no request reads such a row. So when
  the scope reads every live set, one more statement asks whether the shadow holds a row
  of any other set, in the tables the hits are judged by: `loom.memory` for a key, a
  digest, a computed hit or a chunk's parent, `loom.memory_chunks` for a chunk,
  `loom.entity_summaries` for an entity summary (`reads.shadow_holds_other_sets`). It
  reads every stored version, unmerged, in the shadow's range of each table's sort key,
  and stops at the first such row; while one is stored, no such hit is served. An admin's
  `memory.delete_unreadable` of each such row does not reopen those hits, since its
  tombstone keeps the row's label: they are served again once retention or an erasure has
  removed every version of each such row. Under the Postgres authority such a row may not
  be in ClickHouse yet: the wait before these reads leaves out the revisions the scope
  does not read ([waiting for publication](#waiting-for-publication)), and the erasure
  deletes the sets without waiting for the rows that carry them. So, when `loom.memory` is
  among those tables, a statement before that one asks Postgres whether the shadow holds a
  revision of any other set, or whose journal row is not found, that still owes its memory
  row, is parked owing it, or has not shown that row on every replica, or, when a chunk
  hit is judged, a marker of a chunk written to the shadow that no confirm has seen on
  every replica, which names no revision and so no set
  (`pg_memory.other_sets_unpublished`). It reads the owed deliveries and the markers no
  further than 1,001 rows each, whatever they owe or name, and the parked deliveries as
  far as 1,001 that owe a memory row and may send, past the rest; a kind holding more than
  1,000 such rows answers that it holds one. While one is held, no such hit is served
  either. This costs availability on a replicated ClickHouse: a judgment with a chunk's
  hit among its hits is refused after a chunk is written to the shadow, until a confirm
  sees its rows on every replica. Whether the statements run follows the hits, the scope
  and the shadow's live sets, never the rows.

A key names no row on its own: one key holds a row for each writer and session, and a
labelled version of it in the shadow, so the name alone cannot tell which of them a hit
came from. Judged by the rows at its name, a hit that names no row would tell a reader of
the rows hidden from it: served while the reader reads any row there, a key would be listed
with the score a hidden row took; served only while it reads every row, a key whose own row
the reader reads would be left out because a hidden row is stored there. So whether such a
hit is served follows the reader's own scope alone. The trace names the row of a memory hit
by the id the search's head read found, before the answer. A current-state hit's leg reads
`loom.memory_embeddings`, which holds no id: the search names the row it quotes by the id
of that row's live head, read by the row's identity and the one key the hit quotes
(`derived_from`) in one statement for all such hits of the search, after the answer and
before the trace row is stored (`telemetry._name_current_state`), so the read adds nothing
to the answer's latency. A memory or current-state hit whose head neither read found, or
whose read failed, names no row. Nor do the other kinds, only the namespace the leg read
each in: a chunk's row is told apart by its content hash and import user, and an entity
summary's by its writer and user, which `returned_rows` does not hold; a digest is served
by the rows it repeats; and a computed hit is figured from several rows.

It fails closed: a hit no row holds now, such as one whose row retention or an erasure
removed, is not served, since nothing tells whether that row was labelled, and a read that
fails serves nothing. Under the Postgres authority the reads start once ClickHouse holds
every revision committed in the namespace and its shadow that the reader's label scope
admits (`published_reads`), or the read fails. A trace row lists only its served hits,
each with the score it took, and its `result_count` counts those, so neither an admin
reading another caller's searches nor a reader whose entry lapsed is served a key, or a
score, that a hidden row took: a key listed twice in a row, from two rows, is listed once
for each of them the reader reads. The row's `abstain`, `retrieval_risk` and `latency_ms`
still reflect every hit the search took, those a later reader cannot read included. The
label scope is read as the request's own work, with or without a hit to judge, and the
rule's reads then run as private work: their statements count in no part of
`Server-Timing` or of the request's ledger row, so a read costs the same whatever kinds of
hidden hits a row lists. They still carry the op in their `log_comment` (`ch.op_named`),
and their log records are kept. The wait for Postgres runs with or without a hit too, so a
refusal while ClickHouse lags does not tell a list of hidden hits from an empty one. The
trace log's page read is private work as well, since the bytes it reads include those of
hidden hits. The page is ordered and cut before any hit is judged, by its columns other
than the keys, their scores, their rows and their count, then by a hash of the keys,
scores and rows, which orders only rows equal in every other column.

`run.get` judges the run's trace hits, the recalled keys its row stores and the keys of the
report it stores (`memories_used`, `misled`, `likely_used`), which name no row, in one read,
and leaves the keys not served out of `recalled_keys`, its `recalled` count, the row's
metadata and those lists, with the version beside each `memories_used` key left out; a row
whose stored recalled keys are all hidden answers with no `recalled_keys` in its metadata,
as one that stored none does. `run.reliance` judges the keys of the run's stored report and
the memory items of its receipts by the same rule, and the documents and skills of its
receipts by the rule a read of each takes (below). `run.list` leaves
`recalled_keys` out of each row's metadata: nothing reads them from `run.list`, and up to
500 keys a run would add up to 100,000 keys to the page's read. It judges the report lists
and the `memories_written` its rows store by the same rule, those the request's `fields`
serve (`memories_used` for `used_versions`, every list when it names no field), in one read
a page, made whenever the fields serve one, so neither its statements nor its answer while
ClickHouse lags tells a page of hidden keys from one of none. A projection without them
reads nothing. For a scope that may hide a row the read is handed no key, judges none and
serves none; only the request's wait for Postgres runs. For any other it judges the page's
distinct keys in one statement, sent in a table of the request's body (`reads.hidden_keys`,
as every caller of it sends them), then reads the shadow's live label sets and its rows of
other sets, as for any hit judged by its name: under the Postgres authority, with the
statement that asks Postgres for such a row ClickHouse may not show yet
(`pg_memory.other_sets_unpublished`), sent once every live set is read. Since a
`memory_key IN` list narrows `loom.memory`'s primary key past `(org, namespace)` only
where agent, user and session repeat across granules, the first takes up to every row the
namespace and its shadow hold, as private work. The work on the event loop between its
awaits grows with the keys (their encoding, the rows they answer, each row's label test),
and no deadline cuts it: on a loaded machine its longest stall of the loop was about 45 ms
at 5,000 keys and 100 ms at 10,000. So a page of more than 5,000 distinct keys
(`STORED_KEYS_JUDGED_MAX`) judges none and reads nothing: every list the fields serve
answers empty and `degraded` names `stored_keys_unread`, and a smaller `limit` keeps a
page under the bound. A request whose filter, order or fields read the lists waits
for Postgres once, for the revisions of the namespace and its shadow that the
caller's label scope admits, as private work, within what is left of `run.list`'s
judged latency budget (`budgets.judged_budget_ms`, the budget with the gates' waits
it does not price added back), at least 100 ms. The wait for ClickHouse stops 25 ms
short of that (`_STORED_KEYS_WAIT_RESERVE_S`): room for the barrier's read before it and
the two backlog reads after its last pause, which ends at its cap (`wait_searchable`),
so a wait at the barrier past it ends on its own and `loom.pg.search_wait_ms` records
it. The reserve and that record cover the barrier's part alone: a name the scope reads
in part, the shadow always, waits through `admit_readable`, which records no wait and
moves its end on by the time of its probe and its statement, so the deadline is the
backstop for that part, as for the barrier's read. The reserve's cost is lag the
deadline alone would have waited out, which answers unread: at the default 200 ms budget
the wait gets about 165 ms where the deadline allowed about 190. Its fold's
check and its page's judgment both read after that one wait, and the judgment runs within
what is left of the budget once the page is read, at least 100 ms too. When the wait fails
or runs past its time, the judgment runs past its own, or the key read answers more rows
than its keys' ceiling, every list the fields serve answers empty and `degraded` names
`stored_keys_unread`: no key is served unjudged, and the page still answers. Postgres down
or this process's pool busy at the wait fails it as ClickHouse's lag does, and so answers
200 with the lists unread. A failure of any other read fails the op, a Postgres pool's or
connection's failure of the live-set read included, which answers 503: the same failure
answers unread at the wait and fails the op a few milliseconds later. Whether a page's lists
answer unread follows the wait, the count of keys its rows store, the rows stored at them
and the namespace's rows, never which of them are hidden. The bound counts the distinct keys
of every list the fields serve, those the judgment leaves out for a caller served stored
keys among them: a key whose rows are no longer stored, and a per-item decision's key whose
live row is in the mirror. The relied-on orders already read the count of a run's
`memories_used` keys, but not of the other lists, so by varying `limit` and `fields` near
5,000 keys such a caller can roughly count a page's keys of those two kinds. A caller whose
labels may hide a row is handed no key, and the bound gives it no such signal. Its
memory-activity fold (`memory_activity`), its `total` and its relied-on orders read the
lists in the statement that pages the runs. Before it, the part of the rule that holds for
every key of the namespace alike is taken (`key_holders.names_served`): the scope hides no
row of the namespace and its shadow, reads each of the shadow's live label sets, read again
past its cached copy, and the shadow holds no `loom.memory` row of a set no longer stored,
in ClickHouse or, under the Postgres authority, in Postgres alone, which the same
statement asks once every live set is read: the wait leaves out the shadow's revisions of
sets the scope does not read and waits for no parked delivery. These reads run as private
work, after the request's wait, only for a request whose filter or order reads the lists
and a scope that hides no row. Where a check fails, or the wait does, they read every
run's lists as empty, as its rows answer them, so none of them follows the keys hidden
from the caller; a failed wait is noted as `stored_keys_unread`. Otherwise they read the
lists as stored. Whether the reads run follows the request and the scope; what they answer
is the same for every run of the namespace and reads no stored key. The fold, not the
lists, shows that answer: a page whose stored keys are all hidden answers its lists
empty while the check passes too. For a caller served stored keys, the fold, `total` and the
relied-on orders still count two kinds of key the lists leave out: a key whose rows are no
longer stored, and a per-item decision's key whose live row a narrowing moved out of the
namespace into the mirror, which the lists leave out by `live_only`.

`run.reliance` lists the memory items a run's read receipts name, and the keys of the report
its row stores (`memories_used` with the version beside each, `misled`, `likely_used`), by
the same rule. A receipt records the key and the revision an answer carried, whoever read
it, and names no row the reader can be shown to read, so each key is judged as a hit that
names none, in its item's namespace: the run's own and each other namespace the call names,
each under its own scope. The documents and skills the receipts name are judged in their
namespace, whatever the scope. A document is listed while the scope admits a head of it, a
deleted one included: of the newest row under the namespace and under each derived shadow
the scope reads, the newest the scope admits (`source_claims.served_heads`, the head a read
of its passages at a past time takes). A document whose newest row the label condition
leaves out, such as one that carries a removal entry the caller does not hold, answers as
missing, as every document read answers it (`documents.label_hidden`), and so does one no
row holds now, since nothing tells whether the rows removed were labelled. A deleted
document stays listed, though `knowledge.get` of the present serves no deleted head: the run
read it. A document served is left out while the read of the namespace withholds its address under
the same scope (`copy_freshness.served`): a copy of a source whose connection nobody verified
within the bound, a document of a native source past its deletion bound, and a document of a
source past the deadline of an acknowledgement or a declaration it lacks. The bound is
applied to the documents served alone, so its reads and notes follow no document the scope
hides. Where the withhold state cannot be read, the addresses it decides are left out and
`degraded` names `copy_stamps_unread` or `source_withhold_unread`. A skill is listed by the rule of a read of its revisions
(`skills.stored_names`, as `skills.revisions_as_served` reads them): while an act is stored
for it, the scope hides none of its acts (`skills.acts_of`) and, for a caller below writer,
a revision is served now. A skill whose every revision was deleted stays listed to a writer,
as a deleted document does. No skill of a namespace is listed while an erasure that may be
removing its rows is unfinished, or finished since 60 seconds before the oldest act of a
skill kept (`past_reads.fenced`); the acts of a skill left out do not move that start. A
catch-up position names the scope its reader asked for and no stored row, and code carries
no label, so it is listed as recorded. The judgment notes no row it reads
(`audit_label.unnoted`): a receipt names an item and the answer serves none of its rows, so
the request's ledger row keeps its arguments whatever the list holds; with
`include_content`, the read of a document's passages notes the heads it serves
(`past_time.passages_as_served`). An item or a key not served answers as one the receipts
and the report never named: its item, its report entry with the version beside it, its
`misled` and `likely_used` marks and its `not_recorded` item are left out, and a request id
whose every receipt under the call's `keys` and without them is of such an item answers
`found: false`, as one that holds no receipt. With `keys`, only the report's entries of
those keys are judged, as only their items are listed. The request takes each namespace's
label scope first, on the request, then waits for Postgres once for every namespace and its
shadow, for the revisions the caller's label scope admits, that scope loaded once over every
namespace the call names, within what is left of `run.reliance`'s judged latency budget, for
every run it finds and every request id. It judges a namespace's memory keys only where that
scope and the namespace's own both read every row (`label_scope.keeps_every_row`): the two
are loaded apart and can differ, as when an entry lapses between the loads, and a namespace
the wait's scope may narrow was waited for only for the revisions it admits, so a tombstone
it skipped would leave a row live. The receipt read takes a memory item only in a namespace
so judged (`receipted_items`' `memory_in`), so a memory item of any other namespace holds no
place in the read's bound or the answer's cut, and once the wait failed it takes no memory
item, document or skill (its `kinds`). It takes up to 5,000 items
(`STORED_KEYS_JUDGED_MAX`); the cut of 500 items follows the judgment, so the items listed
and `truncated` follow the items the caller is served alone. The judgment makes one read of
each kind of item in each namespace with keys of that kind, side by side, eight at a time,
within what is left of the budget, at least 100 ms. A memory read is the judgment of
`run.get`; a document read is one ClickHouse statement for each name the scope reads, the
namespace and each derived shadow, and under the Postgres authority also a read of
Postgres's heads, a read of the purge records of a head still owed above ClickHouse's row
(`document_removals.purges`), and one confirming read, with sequential consistency, of the
heads owed, purged or published with no ClickHouse row at their version; a skill read is one
statement for each slice of the names a parameter holds (`query_all_sliced`) and one of the
erasure ledger, which runs whatever the acts held, after the caller's writer check on the
request's gate. The receipt reads and the judgment are private work, since the bytes they
read include those of the items left out, and whether the read of a kind runs follows the
receipts alone. When the wait fails, the judgment runs past its time, its key read answers
more rows than its keys' ceiling, or the receipts and the report name more than 5,000 keys,
no memory item, document, skill or report key is listed, `degraded` names
`stored_keys_unread` and the answer's coverage names the gap `access_unchecked` of the
receipts, so it is never complete; the catch-up positions are still listed. A receipt read
that answers more than 5,000 items is read again without memory items, documents and skills,
so the catch-up positions listed and `truncated` do not follow how many of those there were.
Whether those items answer unread follows the wait, the count of items and keys, the rows
stored at those keys and the namespace's rows, never which of them are hidden. The bounds
count, before the judgment, the items and keys the read takes: the memory items of every
namespace whose scope hides no row, and the documents, skills and catch-up positions of
every namespace, hidden ones included; both count two kinds of memory key the judgment then
leaves out, a key no row holds now and a per-item decision's key whose live row is in the
mirror. By varying `namespaces` and `keys` near 5,000 items or keys, a caller can roughly
count a run's keys of those two kinds and its documents and skills hidden from it, and a run
past a bound answers those items unread. That residual is accepted, as `run.list`'s is. A
caller whose scope may hide a row is handed no memory item there, so no memory item of it
counts. The receipt read is not caller-shaped: it runs as the server's ClickHouse user under
none of the caller-shaped row and memory ceilings, which count the rows and memory of the
whole statement, the receipts of the items left out included, so no 422 follows those
receipts. Its time is bounded by the caller-shaped time ceiling, or by the read deadline
where that is shorter, and by nothing when both are 0; a read stopped at that bound answers
504, as one past the read deadline does. Its memory grows up to 256 MiB, where its grouping
spills to disk, and past it for one item's recorded pairs, which do not split. The receipts
of hidden items still add to the read's time, so to whether it ends inside the bound and to
the call's latency, to whether the spill runs out of temporary disk, and, through one item's
pairs, to its memory: no 422 follows them, but a failure past the bound can. With
`include_content` the read of the listed documents' passages, which takes their receipts
alone, stays under the caller-shaped ceilings, and each listed revision's text is read
through its history's own label check.

`run.list` with a `served_key` lists the runs whose receipts name the item only while the
caller is served it, in the judgment `run.reliance` gives the items its receipts name
(`run._keys_served`), made before the receipts are read (`run._runs_served`): a receipt is
filed under the namespace its read named, and what is stored there may be labelled at the
read or since. A memory key is judged only where the caller's scope hides no row of the
namespace; a document and a skill by the rule a read of each takes. An item the caller is
not served lists no run and no `cut`, so the runs, `total`, `coverage` and `degraded` are
those of one no run read. The judgment of a memory key or a document follows the request's
one wait for Postgres, which it takes whatever the fields; a skill's rows are ClickHouse's
alone, so its judgment waits for none. Every judgment runs within what is left of the
judged budget. A failed wait, a judgment past its time or a key read past its ceiling lists
no run, names `stored_keys_unread` and lists an `access_unchecked` gap in `coverage`, as a
memory key does while the caller's labels may hide a row. The judgment and the receipt read,
which runs only for an item served, are private work, so whether they run and what they
read reach neither `Server-Timing`, the request's statement count nor its ledger row.

`run.complete` leaves the hidden recalled keys out of its `recalled` count, which it counts
under a narrowed request too, as it names no key. A client's close counts before it writes
anything, so a count that fails writes nothing and its retry starts clean; a close the
server makes (an idle run's sweep, a session's end) counts none. A client's close whose wait
for Postgres fails is not refused, since a session's end sends it once: it is stored as with
the trace log off, its `recalled` -1, and nothing it writes follows the count. The wait
comes before any trace page is read, so that answer follows the lag alone, never the keys.
The per-item decision check these reads add for a decision's key (`keys_held`, the rule's
`live_only`) runs in the same private work and behind the same wait for Postgres, and only
for a hit the scope may serve: a scope that may hide a row runs none for a key that names no
row.
`run.get`, `run.complete` and `memory.outcome_run` read a run's distinct trace hits, each a
key with the row the trace names for it, in key order, 5,000 a page
(`key_holders.run_keys_served`), judge each page and read the next until the hits run out
or the keys of the served hits fill the cut and the page ends past the last of them, so a
key left out takes no place in the cut, and the last key's hits from other rows on the next
page are judged too. A page's judgment is one stretch of the event loop's work, which grows
with its hits as `run.list`'s does with its keys; the page's size sets how many pages a run
takes, never which keys are served. The label scope is read first, on the request, then the
wait for Postgres, once for the run before its first page, which each page's judgment finds
taken: it runs for every run, and its refusal does not tell a run of one page from one whose
hits left out took more. Each page and its judgment are private work: a page past the first
is read only because hits left out made the cut short or the last key's hits ran past the
page, and the first reads the bytes of hidden hits. The log is sorted by namespace and time,
with no index on the run: `run.get` and `run.complete` read it from a minute before the
run's start, which skips the rows logged earlier, so a search labelled with the run's id
more than a minute before its `run.begin` is not counted; `memory.outcome_run` holds no run
row, so each page it reads scans every row the namespace's log keeps.
`memory.outcome_run` judges only the hits that can take credit: a hit whose trace names
its row, a row of the namespace itself, at a key that can name a memory row
(`ops._creditable_hits`). A key none of whose such hits is served is neither credited nor
counted in `keys_matched`, nor given a place in the `max_keys` cut: a chunk's, a
current-state hit's, an entity summary's or a computed hit's key, a key whose hits came
from the shadow, and one whose hits name no row. It credits, and counts in `applied`, only
the rows the served hits came from, while they are the namespace's own live rows the scope
reads; a labelled row, stored in the derived shadow, takes no credit, nor does another row
at the key.

### What a coding session was served

What a coding session was served is judged key by key, in the statement. In a namespace
where the caller's label scope may hide a row (`session_memory.judged_in`), a receipt
counts toward `memories_served` (`session.list`, `code.agent_sessions`) and is listed by
`session.receipt` only where the scope admits every row of its key under the namespace's
own name and its derived shadow, live or deleted (`receipt_reads._EVERY_ROW_SERVED`). A
receipt names a key and the revision it served, not the row: the shared row, a person's
kept version and a labelled copy of one key are filed alike. So a key with a row the
scope leaves out counts for none of its receipts, and neither does a key no row holds
now, since nothing tells whether the rows removed were hidden. The scope is taken with no
requested version, over the namespaces the caller reads.

A namespace is left unjudged, each receipt counted as it is, a receipt of a key no row holds
included, where the scope keeps every row by the label state it was built from
(`label_scope.keeps_every_row`) and, in an org that may hold a labelled row, reads each of
the shadow's live label sets, read now past the scope's cached copy, while the shadow holds
no memory row of any other set (`key_holders.reads_every_memory_set_in`). A set stored after
the scope was cached, or one a user's erasure took while rows still carry it, makes the
namespace judged. Those checks run as private work, each shadow once a request
(`request_work.memo`), in one batch for each read that finds shadows not yet checked: one
read of the live sets (`namespace_labels.live_set_ids_of`), then one statement for rows of
other sets (`reads.memory_shadows_holding_other_sets`), and under the Postgres memory
authority one more for such rows still in flight, each judged against its own shadow's sets
(`pg_memory.shadows_with_other_sets_unpublished`), asked first. A Postgres read among them
that fails judges every namespace it was to check, so the wait below withholds them and says
why. A caller whose scope keeps every row of every namespace reads the receipts in one
statement, the count and the list alike.

- `session.receipt` adds the judgment to its one read of the session's receipts, before the
  cut of 5,000, so the reads, `totals`, `first_ts`, `last_ts` and `own` follow the
  receipts the caller is served. A namespace the caller administers shows the session only
  where the session's calls, turns or runs lie in it or a serving there is kept, so a
  session it reached only through receipts of memories hidden from it answers as one that
  does not exist (`no_such_session`).
- The namespaces the session was served from are found unjudged, at most 513, and each is
  judged by the reads that serve from it. More than 512 marks the receipt `truncated` only
  where the caller reads every one of the 513 and each holds a receipt it sees, kept as its
  servings are kept (`session_memory.served_past_cap`, through
  `receipt_reads.served_past_cap` as private work, read beside the receipt's halves; a count
  that fails marks no cut and notes `session: cut_unread`). A namespace it does not read,
  one where it sees only another person's receipts, or one where the judgment keeps none,
  marks no cut, and a cut past the 513 found is not judged; a caller that administers every
  one and whose scope hides no row there needs no count statement.
- The count of a page of sessions reads every receipt of the page first and counts again,
  as private work, only the namespaces it judges (`receipt_reads.judged_served_counts`):
  whether that second statement runs follows the receipts of the page, those of memories
  hidden from the caller too, so it reaches neither `Server-Timing`, the request's
  statement count nor its ledger row. A memory-only session of `code.agent_sessions` whose
  every receipt is judged out is not listed.
- Both reads take the receipts of memories hidden from the caller and test the rows of
  their keys, so the request holds its store figures back where the org may hold a labelled
  row (`request_work.withhold_store_parts_in`, or `withhold_store_parts_under` over the
  receipt's scope).
- Under the Postgres memory authority each judged read waits for ClickHouse to hold what
  Postgres committed in the judged namespaces and their shadows that the scope admits
  (`pg_validation.published_reads`). A wait that fails withholds those namespaces: the
  list keeps none of their receipts, the count counts none, the cut is not marked, and the
  answer notes `session: servings_unpublished`. Where the withheld servings leave
  `session.receipt` nothing to show, it answers the wait's error (a retryable 503), as for a
  half that failed, not `no_such_session`.
- Removals that could not be read leave out every row that carries an entry, and label sets
  or items that could not be read leave out their rows, so the receipts of those keys are
  withheld. A label state that cannot be loaded fails the read: `session.list` and
  `session.receipt`, whose cache is keyed by the scope, answer 503, and
  `code.agent_sessions` counts the memory half at 0 and notes
  `code_index: memory_sessions_unread`.

### Audit rows of labelled rows

An audit row is filed under the namespace its op names, the target for a shadow row, and
every reader of that namespace lists it. So the audit row of a write, a removal or a read
of a row stored in a shadow, or of one that carries a removal, holds the row's label in
its subject under `row_labels`: the name the row is stored under and its
`input_namespaces`, `label_set_id` and `reach_removed`, one entry for each such row it
names (`server/core/audit_label.py`). A row with a label set is named by its shadow,
whatever name a read presented it under. A receipt that names its rows sets the entries
itself: `memory.set`'s, `memory.set.verdict`'s (the row and each peer it names), the
`knowledge.upsert` row, `memory.bulk_set`'s, a revision's (`memory.update`,
`memory.update_by_id`, and the `memory.revision` row of a Postgres commit),
`memory.unsupersede`'s, `knowledge.restore`'s, the `memory.proposal_accept`,
`memory.proposal_reject` and `memory.proposal_reopen` rows of every decision on a proposal
(`memory.proposal_decide`, capture review, the curator's publication and the owner's rules
under `run.grade`), a document's protection and hidden-text rows, and the
`memory.sensitive_read` row of a key, version, history, evidence or chunk read or of an
export. `memory.bulk_set`'s row names its first 200 stored rows and counts every one, so it
carries the entry of each labelled row it counts, named or not, and `knowledge.bulk_add`'s
batch row carries the entries the request noted at the address of every document it
counts: neither is served to a reader of only some of the rows its `count` counts. The
`memory.copy_rule.run` row of a preview or run carries the entry of each labelled copy
whose state it counts, and of each label a write of the run computed for a copy some
reader of the destination does not read, whether its bound deferred the match or not,
beside those the request noted of the proposals it wrote. It carries no candidate's entry:
its counts over the source are answered only to a reader of the source who holds every
removal entry of it ([copy rules](copy-rules.md#who-reads-a-runs-record)). The row of a
preview, the owner's run or a requested run counts what its caller was answered. A
scheduled run's row, which has no caller, counts what each copy at a candidate's key
decided, a copy no request reads included. Its count of stopped copies covers those under
the destination's own name. Either row's `pending` counts only the undecided proposals
every reader of the destination reads, which carry no label ([copy
rules](copy-rules.md#answer)). The
`curator.opinions_request` row of a filed request names no proposal, and its counts turn
on the row the plan judged of each id, so it carries the entry of each judged row that
carries a removal, whether its proposal is asked about or passed over: a newer copy of an
id that is passed over can displace an older one the plan would ask about. A copy the plan
does not judge adds none. A request passes over a proposal stored in the shadow, which the
curator's worker never reads, as `labelled`, so its entries are those of the proposals of
the target that carry a removal ([filing a request](curator.md#filing-a-request)). `erasure.export` reads
no shadow (every export read leaves the reserved names out), but it reads the label
columns of the memory rows it exports, so its row carries the entry of each `high` row
there that carries a removal. A source's rows of the copies it stores name each copy by
its address's hash alone, which no note reaches, so they carry the copy's entry
themselves: the `knowledge.source.worker.put` row of each copy a put or a media job
stores, and the `knowledge.source.worker.put_batch` row of a call, which carries the entry
of each copy it counts. A copy is stored in its home, never in a shadow, so such an entry
is that of a copy that carries a removal. The `decision.cascade` rows of the decision
cascade and the `decision.version` row of a version or proposal a placement writes name a
decision beside its document's namespace and address hash. Each carries the entry of the
decision's row as the pass or the placement read it, beside the entries the request noted
(`audit_label.with_labels`). A mined decision carries the removal entries of the documents
it is mined from ([mined decisions](#mined-decisions)), so only a reader of the decision
is served the row, also where the act writes no row a note reaches (a keep, a retire over
a tombstone already in, the second phase of a privacy delete) and under
`loom decisions extract`, which notes nothing. The `decision.version` rows of a said time a
placement stores, of a settle the extractor writes when a document stops stating a
decision, of a settle of the cascade's version leg, of a narrowing or of a re-derivation's
restatement or expiry, of the re-derivation receipts of the versions the cascade's version
leg or a narrowing purges, and of a decision a narrowing or a widening moves (`moved`,
filed under the store it moved to: a move copies the decision's label), and the
`decision.record` and `memory.delete_version` rows `loom decisions extract` writes, carry
the entry of the decision's row the same way, the one each read. A settle whose row does
not move notes nothing, nor does the cascade's or a narrowing's read of the head. A
`decision.record` row carries the label of the row the write stored: the label derived from
the document joined with what a row it wrote over carries. A cascade row about a key whose
head the pass did not read leaves the document's namespace and address hash out and carries
no label: the record of a purge stays listed to every reader of its namespace and names no
document. A subject whose rows carry no label stores no `row_labels`.

`memory.bulk_set`'s row carries the entries of the rows it wrote and no peer's, so it
names no merge or refusal that turns on a peer some reader of its namespace may not read.
The batch's conflict check reads the target's own rows the writer's label scope admits,
less every row that carries a lapsed removal entry (`label_scope.beside_write`): its peers
are unlabelled rows and rows that carry a removal entry standing at the write. Every
reader of the namespace is served such a peer when the batch is written, but the batch's
row is judged when it is listed (`audit_label.served`), and a removal entry standing at
the write may lapse later or go unread for a reader at list time, who is then not served
the peer. So when a row it read carries a removal entry, the check also reaches the
verdict the rows it read that carry none reach alone (`ConflictResult.unlabelled`). An
entry merged or refused where that verdict is another one is in neither `merged` nor
`rejected_pinned` (`BulkVerdictPlan.file`), and neither is a repeat of it: no stored row
records such an entry, and the row tells that reader of it as of an entry never sent. An
entry merged or refused where the unlabelled rows reach the same verdict alone is named, a
row carrying a removal entry read beside them or not. The verdict reached alone is reached
over the unlabelled rows the check read: a row carrying a removal entry takes a place
among the nearest rows a check reads, so an unlabelled row it pushed out is in neither
verdict. `duplicates` and `conflicted` count every entry stored as a duplicate or in
conflict, whatever peer decided it, as the `memory.set` receipt names the verdict of the
row it describes: a reader served the audit row reads every row its `count` counts and is
served each one's `status`. Under the review rule `conflicted` also counts a proposal
whose conflict mark landed, which keeps `status` `proposed`; `memory.proposals` answers
its flag in `flagged_total`, which counts the peers the reader is not served too. A peer
that lapses later is hidden in place from those rows and the audit row alike. Its entries
stay those of the rows it wrote, so the removals a peer carries never decide whether its
writer is served it.

A per-item decision is stored in its collection's mirror with no label, and only a reader
the current list of the item it governs from admits reads it
([per-item decisions](decision-lineage.md#per-item-decisions)), while the
`memory.sensitive_read` row of its read (`memory.get` by key, `memory.get_by_id` with or
without a time field, `memory.history`) and the `decision.review` row of its review are
filed under the collection. So are the `namespace.restricted_access` and
`namespace.platform_access` rows of a read or review of it by id, whose call reaches the
collection only through the decision (`decision_mirror.note_admitted_item`). So each such
row names the decision's key, and its `row_labels` carries, beside the decision's own
label where the call read its head, the entry of that item (`audit_label.item_entry`): the
collection's shadow, no label set, and under `items` the item's mirror and `address_hmac`,
a keyed hash of its address there: the hex HMAC-SHA-256
of the compact JSON `[mirror, address]` under a key that is the HMAC-SHA-256 of the label
`per-item-read-audit` under the root secret (`LOOM_JWT_SECRET`;
`decision_mirror.item_hmac`). The row stores no address: an address can end in an upstream
title's words, a person's name among them, and the audit log outlives the item and every
erasure. Without the root secret a reader of `loom.audit_log` can neither reverse the value
nor confirm a guessed address. No op serves `row_labels` and no caller chooses the item, so
the value binds no org, and an absorb under another org name keeps the row's item when the
deployment it comes from has the same root secret. A reader
is served the row only while it would be served the decision the subject names by
`memory_key`: the audit readers run the decision's own check for the caller
(`decision_mirror.admitted_item_hmacs`, installed by `server.wiring`) through the
collection's live mirror, as a read of the decision finds it (`decision_mirror.item_mirror`),
reading the records of every decision a page names in that mirror together (one statement,
its keys bound a slice at a time), and serve the row only when the check admits the caller
and the item the decision governs from has the keyed hash the row holds. The check notes no
item as served, so the reader's run records no read of the item. A decision purged or moved
out of the mirror, one that governs from another item now, a mirror the collection's reads
no longer fold in, a check that fails, and a row written before a rotation of the root
secret, which gives every item another value, or brought by an absorb from a deployment
under another root secret, serve the row to nobody. So does an access row of a call by id
the item's list refuses or that fails before the list admits its caller, or of a repeat
answered from a stored answer that served a mirrored item, which keeps no decision key: it
carries an entry of the collection's shadow with no label set and no item
(`audit_label.unread_entry`), which no label scope admits. So does a `decision.review` row
that names its `review_rule` (`audit_label.PER_ITEM_REVIEW`), which only the review of a
per-item decision sets, and carries no item entry, as a build that wrote none stored it:
it cannot be judged against the item's list, so `served` serves it to no caller,
`LABELS_SQL` reads its labels as `null`, which no count counts, and the evidence pack's
estimate leaves out every row whose subject names `review_rule`.

Every other audit row of a request or a worker pass, the transport's row of an audited op
among them, takes the entries of the rows the request noted that its subject names. The
memory and document builders, `memory.set`, `memory.pin`, a version delete and
`memory.import_evidence`, of the chunks it stores, note each labelled row they write. The
reads that serve a request its rows note each labelled row they serve, a writer's own
shadow row (`own_actor`) among them: the memory store's `get_by_key`,
`get_by_id`, `heads_by_ids` and `kind_heads`, under either authority, the version a key
pair serves (`labels.split_key`), the head `memory.evidence` serves under a `*` user or
session (`evidence_reads._key_head`) and the source memories it serves for a derived row
(`evidence_reads._source_memories`), the documents `document_pair`, `served_document`,
`served_documents` and `served_heads` serve, and the chunk read `knowledge.synthesize`
serves. So an op that acts on a row it read there and writes nothing files an audit row that
carries the row's entry: `memory.unlock` of a row with no lock, `memory.unpin` of one with
no pin, a repeated `memory.set_aside`, a `memory.verify` revoke with nothing to revoke, a
`memory.change_request_decide` reject. A write's read that leaves no row out
(`get_by_key_for_write`, `heads_by_ids_for_write`, `kind_heads_for_write`) notes nothing.
The ops that read a row with no label condition note it only when the request's label scope
admits it (`audit_label.note_admitted`): `memory.outcome_run`, `memory.redact`, whose scrub
writes no version row, and `stewardship.assign` and `stewardship.review`, whose head read
notes the rows their target is judged by (an assign that reads no head notes them from its
label read alone): its live rows under the namespace and its shadow, else its newest
deleted one, each read with its label columns whatever the condition leaves out. Of a
memory's rows the read notes those the scope admits, and of a document's, through
`audit_label.note`, those `documents.label_split` admits. So the audit row of an assign of
a deleted target, or of a document stored in the shadow, or under Postgres of a memory
stored there, any of which reads `missing`, carries the label too, whether or not the
assign changes the item. `knowledge.dedup_resolve`, where `document_pair` serves no
document, reads the target's deleted head with no label condition too: it judges and notes
that head only when the scope admits it, and judges one the scope hides
(`label_scope.hides`) as none, as at an empty address. A note of a row the caller is not
served would drop the caller's audit row of the call from its own list, which would tell it
the row exists. A copy rule's preview, owner's run or requested run is held to the same
rule: its row counts what a copy decided only for a copy the caller reads. A scheduled run
has no caller, so its row counts what a labelled copy decided and carries the copy's entry.
A row is noted under its org, its target and each of its key, id, URI, document id and
content hash, and an audit row of that org and target takes the entry of each noted row one
of whose identifiers is a value in its subject; the transport's row keeps the naming fields
of an op's input as sent (`audit.input_subject`). An entry so rides only an audit row that
names its row, or a value the row shares, which lists the audit row to fewer readers, never
to more, and a request that touches many labelled rows hides no other row's audit row. The
versions a keyed write, a delete or `memory.restore` leaves behind without serving them to
its caller, under the other name or hidden from it (`tombstone_unannounced`, a document's
`_remove_unserved`), are noted for no audit row (`audit_label.unnoted`), so the caller's own
audit row of the key or address is listed as it would be with no such version. A read judges
inside `audit_label.unnoted` the rows it serves none of too: a search at a past time judges
the heads of the ingestions it found under another embedding model only to tell whether its
block lists `cut` (`past_time._left_out`). The rows the owner's proposal rules decide under
`run.grade` are noted for none either (`run._policy_apart`): the grade notes only the
decided rows its answer names, those its caller's label scope admits.

`audit.list` (and the audit section of a compliance report, which pages through it), a
namespace snapshot's audit tail, `erasure.export` and the audit chain of `memory.lineage`
serve such a row only when the caller's label scope of each entry's target admits the
entry, as it would admit the row (`label_scope.admits`), and serve no subject with
`row_labels` in it. An entry that names `items` is judged by the decision its subject
names, as [the read of a per-item decision](#audit-rows-of-labelled-rows) above says: the
row is served only to a caller the decision's own check admits while the decision governs
from the item the entry names, and only to a request whose per-item scope serves the rows
its check admits (a namespace snapshot only with `include_per_item: true`; a compliance
report, whose route binds no per-item scope, never) and that is its caller's own read
under no audience, the one read a per-item decision is served to
(`source_access.serves_copies`, installed as `audit_label.install_copies_check`). No role
reaches past the item's list: an admin of the collection the list leaves out is served
neither the decision nor the row. The check runs as private work, so a refusal adds
nothing to the answer's `Server-Timing`, and the answer is marked as one that read a
mirror only when a row it answers names an item or carries a label set its scope reads
through items (`audit_label.answered`): a row the check admits that the page reads past
and does not answer marks nothing. When the filters on `audit.list` allow
`memory.sensitive_read`, Loom omits database details from the header before reading any
rows. The decisions of each mirror are checked apart, and a check that fails admits none
of its mirror's; one that could not verify its answer also marks the answer the server's,
since a row it leaves out may be one the caller is served. A build that does not read
`items` judges the entry by its columns, which no label scope admits, and so serves the
row to nobody. An entry that cannot be read serves the row to nobody, and a scope that
cannot be loaded fails the call. A request with no caller reads the plain filter, so it is
served no row whose entry names a shadow. A row left out takes no place: a page of
`audit.list`, `memory.auto_retirements` or an `erasure.export` audit section and a
snapshot's audit tail read on past the rows they leave out until they hold their size, so
neither their count nor their end counts those rows, the cursor of the next page is
sealed, so it holds no time or request id of a row left out, and the reads run as private
work, so no `Server-Timing` part counts them; only the page's time grows with the rows it
reads past.

What the filter leaves on the request is that of the rows the page answers
(`audit_pages.decided`, `audit_label.answered`). The label scopes it takes are noted for
the run's record of its reads and a snapshot's per-item entry by the answer, and each
loads its label sets' items within a bound of its own
(`namespace_labels.item_loads_apart`), so a scope of a row the page serves loads its items
whatever the scopes of the rows it leaves out loaded first, while the scopes built so for
the request have loaded fewer than `LABEL_ITEM_ROWS_APART_MAX` (40,000) item rows in all,
those for a count included; a scope built after that loads within the request's own
bounds. The page reads no batch past the one whose filter built such a scope, and answers
that batch only when it is the page's first, so a page always moves on; otherwise it ends
where that batch starts (`audit_pages.fill`). Either way its cursor stands between two
batches, where the bound of its scan could put it, and whether it ends there depends on
the label targets of every row it read, not on which of them it serves. The pages of an
evidence pack's audit file (`audit.org_wide_pages`) each hold what `limit` rows read serve
and cannot end early: once the tally is spent, each scope their filter builds loads its
items in the request's own item memo, within its bounds, as a read outside the filter
does, so a set a served row carries that no longer fits there, after the scopes built
before it (those of rows left out among them) loaded theirs, is refused and the row is left
out of the file. A mark of a read of a mirror its checks make marks nothing
(`request_work.mirror_marks_unnoted`), and the answer marks what the rows it answers need
(`LabelScope.per_item`, `LabelScope.own_only`). A `degraded` entry its checks note is
dropped. A platform grant that admits a scope's gate or item checks is kept on the scope
(`LabelScope.platform_access`), and by item for an item check (`ItemsChecked.platform`),
and leaves its `namespace.platform_access` row each time a read takes the scope
(`namespace_labels._note_taken`); one that admits the check of a per-item decision is kept
for the request by the decision's mirror. The filter's own admissions are kept in a set it
drops (`request_work.platform_access_held`), so it leaves no such row, and the answer
leaves those of the scopes and decisions of the rows it answers. A count of left-out rows
that failed while the filter took a scope still marks a snapshot's per-item entry as
uncounted, whichever row the scope was taken for (`per_item_scope.deciding`): the count
fails closed ([reading the trail](../features/observability/audit.md#reading-the-trail)).

A count of audit rows counts only those its caller would be served: the proposal
decisions of `curator.status` (its `proposals` counts and `overridden_30d`), the restore
records the `below_precision` gap of a document read or search at a past time counts, the
rows `/v1/admin/audit.summary` counts for each event type with their first and last
times, and the last activity `admin.users` and an evidence pack's `grants` file answer
for each account, with the evidence of a person that a `human:` row gives
(`admin_users._activity`). The statement reads each row's labels as the server judges them
(`audit_label.LABELS_SQL`), none for a subject without `row_labels`, and the server judges
each distinct label once, as it judges a row that carries it for `audit.list`
(`audit_label.served`), as private work that adds nothing to `Server-Timing`
(`audit_label.served_labels`). A label that cannot be read is counted for no caller, and
so is one that holds a per-item item entry, which `audit.list` judges by the decision the
row's own key names. A statement that reads the distinct labels of its rows reads every
label that holds such an entry as `null` (`audit_label.COUNTED_LABELS_SQL`), so the reads
of per-item decisions, whose labels each name their own item, make one label list and not
one each. The admin summary and the last activity leave out, as an org-wide `audit.list`
does, the rows of a restricted namespace the gate refuses the caller, of a repository the
gate does not show it (`context.repositories_hidden`), of a namespace whose default label
the request does not hold and of a collection it cannot read, and an erasure row under `-`
that names one (`erasure_audit.erasure_rows_shown`, and `erasure_rows_shown_by_org` for the
summary's orgs at once). The last activity reads the namespaces an `audit.list` by the
caller that names no namespace reads (`context.resolve_org_scope`): a caller that reads the
org whole also leaves out a namespace its claim names that the gate refuses it, such as a
claim capped at a revoked grant, and any other caller reads only the namespaces it reads,
with no erasure row under `-`. In an org other than its token's own the summary, a platform
admin's, is shown only the repositories a platform grant there admits it to, on each or on
the trunk whose readers a branch takes (`context.repositories_admitted`): its statements
read that org's repository registry themselves and bind only those. Of the rows left each
reads the label lists first, then counts or dates, in a second statement, only the rows
whose list is served. Both bound the same unit, the label lists of that first read, at
50,000: the summary's pairs of an org and a label list in its window, and the last
activity's lists of the actors it answers for, a page's in `admin.users` and the org's in
the evidence pack. Each bound counts every list of the rows read, served or not, so a read
passes it or not whatever labels the caller is served, and a row of a namespace the caller
does not read counts toward no bound. Past it the summary answers 422 `SCOPE_TOO_LARGE`,
`admin.users` answers no last activity and no count of active users and names
`identity: last_active_unread` in `degraded`, and the evidence pack writes each grant's
`last_active` null with `last_active_withheld` true. A label state that cannot be read
answers the summary's 503, and withholds the listing's and the pack's last activity the
same way; a scope that a failed read cut (a grant, the restricted set or the repository
registry unread) answers the pack's 503, as its scope read does, and the listing's.
`admin.users` reads an account's contact email, password flag and the evidence of a person
its namespace rows give from the namespaces its last activity is read from alone
(`admin_users._account_scope`); where the collections the caller reads cannot be told it
withholds them with the last activity and also names `identity: contacts_unread`. The
retirements that gap counts beside the restore records (`loom.chunk_supersessions`, which
holds no label column) are read under the names the request reads, its target and the
shadows it may read, and count the same way: one counts only when the first chunk of the
ingestion it retired passes the request's label condition, in the statement, as the
document reads judge that ingestion, and one whose chunks are gone or stamped by an erasure
counts for no caller.

### Legal hold counts

A legal hold preserves every document of its scope, a copy under a removal and a document
in the derived shadow included, and its counts are the record of what it preserves. The
hold ops answer them only to a caller whose label scope keeps every row of the namespace
and of its shadow (`label_scope.keeps_every_row`), and answer them null with
`counts_withheld: true` to any other admin, before any count is read. A shadow's waiting
document counts only where the caller is served its head, since the label state cannot
vouch for a set this process has not loaded; a request with no caller counts every one. A
hold's document list and a document target's title take the caller's removal condition,
and so does a source's `documents_on_hold`; a source's `deferred_deletions` counts every
document's records and is withheld from such a caller with `hold_counts_withheld: true`. A
hold op's audit row records its counts over every document, whoever sent the op, and
`audit.list` and `erasure.export` serve each count only to a reader the hold's answer would
serve it to, null with `counts_withheld: true` to any other
([legal holds](legal-holds.md#counts-and-labels)). An erasure's `held_skipped` and
`waiting_on_holds` count the documents it skipped in any namespace it reached, so in an org
that may hold a labelled row a caller with a principal is answered neither, with
`hold_counts_withheld: true`, and no wait row is read for them.

### Counts over every document

A source's removal for good, a retention change and an exclusion rule delete every copy
of the source they reach, a copy under a removal included, and their counts are the
record of what goes. Each answers them only to a caller whose label scope
keeps every row of the namespace and of its shadow (`label_scope.keeps_every_row`,
through `served_counts.counts_whole`), decided before anything is read; a request with no
caller counts every row. Where the caller's label scope cannot be read,
`knowledge.source.set_retention`, `knowledge.source.set_rules` and
`knowledge.source.remove` answer as to such a caller and name `label_scope_unread` in
`degraded`, rather than fail.

- `knowledge.source.remove` answers `documents_pending` and `documents_on_hold` null with
  `documents_withheld: true` to any other caller, and a worker source's removal answers
  `copies: retiring` whether or not a copy is left. The change row of cause
  `source_removed` keeps the count whole: no op serves it, and the retirement worker
  reads it.
- Whether such a caller's retention change may delete is told by its values alone
  (`source_controls.may_delete`): a retention where none was, a shorter one, one over
  more item types, or following the store. A change that clears, lengthens or narrows
  retention reaches nothing the retention in force keeps: its dry run answers no
  `would_delete`, and it is in force at once.
- The dry run of a retention change that may delete, of follow-the-store and of
  `knowledge.source.set_rules` answers such a caller a `would_delete` with every count
  null and `counts_withheld: true`, and each added rule's preview with no match, sample,
  unchecked count, `over_half` warning or meeting id. It reads no document and no hold,
  and its `preview_sha256` binds the change's values alone
  (`source_controls.withheld_sha256`; follow-the-store's binds the check too), so a
  confirm is stale only when its bucket left the hour or the source's state moved. The
  name and the hash are checked before any stored item is scanned or planned.
- Every such change that may delete, and every rule such a caller adds but a `document`
  rule, takes the confirm and opens a pending change, whatever it matches. So for a
  change such a caller opens, the answer's shape, the confirm and its refusals do not
  tell what the namespace holds. The pending change deletes what it reaches when its
  hour is over: the governance pass applies the change's values, not its list of
  candidates.
- Every answer to such a caller withholds the counts of the pending changes it carries
  (`documents` and `by_type` null), in the `set_retention` and `set_rules` answers and in
  the `change_pending` refusal; the tallies of each rule a `set_rules` answer lists
  (`removed`, `excluded` and `unchecked` null); and the store check's counts, times and
  error in a `set_retention` answer and in the `store_check_required` refusal (`checked`,
  `total`, `missing_at_store`, `started_at`, `finished_at` and `usable_until` null,
  `error` `''`), the answer that starts a check included, as list and inspect answer
  them below. A rule removal's `returns_now` is null too, with
  `returns_now_exact` true: the gate keeps an item out of the store's listing even where
  Loom stores a copy of it under a label, so the count of what returns gives back the
  rule's tally.
- One refusal still depends on documents such a caller is not served: a confirm whose
  plan passes 200,000 rows answers `SCOPE_TOO_LARGE`. The withheld hash costs no read, so
  a caller can probe that bound by varying `retention_days`. The bound stays as the limit
  on one request's work.
- `knowledge.source.list` and `knowledge.source.inspect` answer such a caller, a
  namespace admin included, none of the counts a source's governance or its turn maps make
  over every document, decided once from its label scope before any is read
  (`served_counts.counts_whole`, the scope taken inside `request_work.uncollected()`), and
  `counts_withheld: true`: `retention_pending` and `retention_unknown_time` read 0,
  `excluded_items` and inspect's `time_precision_counts` `{}`, and each pending change's
  `documents` and `by_type`, each rule's `removed`, `excluded` and `unchecked`, the store
  check's `checked`, `total` and `missing_at_store` and `sync.store_deleted_held` are
  null. A scope that cannot be read answers the same, and `degraded` names
  `label_scope_unread`. Inspect's `retirements` (the retirement records' counts by
  mechanism and cause and the last listing decision) is null too, for every source whose
  copies live in the namespace whatever its kind, and a shared or namespace-assigned
  source's `sync.removed` reads 0: a retirement counts every copy it retires, one a lapsed
  removal entry hides included, and inspect decides for every such source when it reads
  them (`sources._retirements_read`). The store check's `started_at`, `finished_at` and
  `usable_until` are null and its `error` `''` too: a check asks the store about every
  transcript, so how long it ran, and where it stopped, move with how many there are. The
  governance rows are read for every caller, so the statements are the same; the turn map
  count and the retirement records are not read for such a caller. The request holds its
  store figures back, since the rows' size moves with those counts and with the address
  where a pass stopped. `rule_counts` counts the rules, not documents, and is answered to
  every reader. The compliance export copies `counts_withheld` with the listing's counts,
  so its zeros are not read as counts.
- A shared namespace source (`domain.served`) records what its turns count over every
  document it lists, a document under a removal entry included, and the mining worker
  keeps its counts over every copy of it. List and inspect answer such a caller none of
  them, by the decision an assigned source's counts take (`source_passes.counts_decided`,
  `sources._uncounted`, `sources._withhold_unserved`), and mark its entry
  `counts_withheld`: its `sync` block reads as of a source that counted nothing (every
  count 0 or null, `error` `''`, no held file, block issue or container), and its
  `progress` counts, `last_good_pass` counts, extractor and re-derivation counts,
  overlaps, each team's `documents`, each channel's `documents` (the catalogue's count of
  every copy), `oldest_seen` and `beyond_api_window`, inspect's `retirements`, its mining
  counts and its mining view's spend and `discovering` are left out. An assigned source
  whose copies live in the namespace gets no mining counts, spend, `discovering` or
  `retirements` either. The mining of a source whose copies live in a mirror is read as
  before: its own access decides it. The shared source's `status`, `health`, pause,
  revocation and the times it was asked for and synced go to every reader of the
  namespace: they tell whether a turn failed, not what it counted. `knowledge.catalog`
  reads the label scope once for each namespace with a source whose copies live in the
  namespace, before it reads a card's counts, and `knowledge.source.list_org` once for
  each namespace with such a source; both answer such a caller no progress or pass counts
  for it. The catalogue counts every copy of any source whose copies live in the
  namespace, a source worker's registration and an assigned source included, its ledger
  books every copy's writes to the source, and its mode advice reads that spend and the
  reads of the copies, so of each such source it answers no card `documents` or
  `cost_30d`, no channel or team item's `documents`, `oldest_at` or `newest_at`, no
  progress figure, no advice `signals` and no `demote_live` move, and marks the card
  `counts_withheld`. It decides only for a request that fills a part that reads such a
  figure (`items` or `mode_advice`, both filled by default, `progress`, or `cost_30d` to a
  namespace admin), leaving the flag out otherwise, and
  reads no count generation or ledger row of a source it withholds; `list_org`
  answers no `detail`, `failed_counts` or `lagging_container`. A retry by
  `knowledge.source.sync_now` answers such a caller no `requeued`. An update answers its
  admin no channel's `documents`, `oldest_seen` or `beyond_api_window`, no lap counts for
  a re-derivation it cancels or resumes, and in a profile preview no backfill `items`,
  each with `counts_withheld`; a card update, whose items carry no count, makes no
  decision. The smallest unshare bound a page store source holds at its rate counts every
  page it stores, so an update holds such a caller's bound to the sync turns' floor
  alone, which counts no page, refusing one below it with that floor, and accepts any
  larger one: a source that grows past its bound keeps it too, its passes running as
  often as the turns and the budget let them. Each request that withholds holds its store
  figures back.
- A switch preview's narrowing (`decision_narrowing.preview`) answers `decisions` null,
  its counts and its list of affected keys withheld, to a caller whose label scope leaves
  a row of the namespace out (`LabelScope.leaves_out`), decided before the lineage is
  read: a decision is stored in the namespace itself with the removal entries of the
  documents it was mined from, so a key or a count could be of one the caller is not
  served, and which versions of a served one move depends on the copies it is not served.
  A caller served every row is answered every decision, a sensitive one with no scenario.
- Every reader of the namespace lists a pending change: in list and inspect, in the
  `change_pending` refusal, in the `pending_change` of an answer that changed nothing,
  and in `rules[].pending_change`. So in an org that may hold a labelled row, or whose
  label state cannot be read, whether a change waits its hour is decided by its values
  for every caller, a caller who reads every copy included
  (`served_counts.plan_decides`): a retention change that may delete
  (`source_controls.may_delete`), turning follow-the-store on and every added rule but a
  `document` rule open a pending change whatever they find, and a change that may not
  delete is in force at once. Otherwise a change that waited only because its plan found
  a document would tell a reader whose labels hide that document that it exists. Such a
  change that finds nothing waits its hour with no candidate. Only in an org that holds
  no labelled row does what a change finds decide, as there no reader is hidden a row.
- Still open: a store check's `state` still reaches such an admin: whether a check is
  still running, stopped or done, and when a done one turns stale, can move with how many
  transcripts it asks the store about, hidden ones included.
- An audit row of these ops records the counts of the answer before they are cut for its
  caller, whoever sent the op (`served_counts.answered`): a removal's `documents_pending`
  and `documents_on_hold`, a retention change's `documents` and `by_type`, a rule change's
  `matches` and `documents`. A count the op never took, such as a withheld dry run's, is
  null, and so are a mirrored source's removal counts. Each op counts the source's copies
  in their home alone, never in a derived shadow, where no source copy is stored
  (`source_worker_turns.upload_label` refuses a label that names a namespace, and
  `labels._refuse_upload_items` one drawn from per-item reads), so a counted copy carries
  no label set and is hidden from a reader only by a removal entry whose rule lapsed.
  Beside the counts the row names each removal entry of the namespace whose rule had
  lapsed when the op counted, whoever holds it, by a hash keyed by the root secret and
  bound to the org and namespace (`label_hmacs`, `served_counts.label_hmac`): an entry
  names a namespace, which would let a reader confirm a guess. A request with no caller,
  whose scope reads no removal, names them as a principal that holds none reads them
  (`namespace_labels.principal_scope`), so its row names what a caller's row names. Only
  these three ops read that scope (`counts_whole`'s `records_entries`): a source read,
  which asks `counts_whole` too, reads nothing more for a request with no caller. The list
  is null where the label state could not be read, where its removals went unread or past
  `label_removals_max`, and past 1,000 entries (`LABELS_RECORDED_MAX`). The hashes are
  computed when the op builds its audit row (`served_counts.labels`), so a source read
  computes none.
- Every reader of the namespace's audit lists the row, so `audit.list` and
  `erasure.export` cut its counts for each reader when the row is read
  (`served_counts.audit_counts_shown`, `served_counts.audit_subject`). A reader is served
  them when its label scope keeps every row of the namespace and of its shadow now
  (`keeps_every_row`) and holds every entry the row names (`LabelScope.lapsed_held`). The
  copies the op counted may be gone, and the entries they carried with them, so the
  reader's label state now cannot say whether it read them: the row's own list decides,
  and an entry the namespace no longer lists as lapsed serves the counts to no reader with
  a caller. A reader that holds more than 1,000 lapsed entries is served no row that names
  one. A request with no caller reads every count. Any other reader, and one whose label
  state cannot be read, reads each count null beside `counts_withheld: true`, without the
  list, and `audit.list` answers the row with `row_hash` `''`. A null list names an
  unknown set of entries, so its row serves its counts to no reader with a caller, even
  once the namespace lists no lapsed entry; a row an earlier build wrote for a request
  with no caller holds a null list too, and stays withheld. A row with no list, which an
  earlier build wrote, names no entry a reader can be judged on, and is served as a count
  over the shadow's documents is: to such a reader only in an org that may hold no
  labelled row (`label_scope.may_hold_labelled_rows`). Replacing the root secret
  (`LOOM_JWT_SECRET`) changes every hash, so a row written before it that names an entry
  serves its counts to no reader with a caller. `namespace.snapshot`'s audit tail leaves
  the counts out for every caller. The ops hold their store figures back in an org that
  may hold a labelled row.
- The admins' email of a removal for good leaves the server and cannot be cut for each
  reader, so in an org that may hold a labelled row it names the source and why with no
  count, and is sent whatever the removal found.
- The `knowledge.delete` row of each page a retirement of a source assigned to a worker
  subject retires, and the one a released legal hold files, count the documents they
  delete (`documents`) and name each by its keyed hash (`address_hmacs`, or an earlier
  build's `address_sha256s`), a copy a reader's labels hide included, whatever the org's
  label state. Each also names, as a source op's row does, the keyed hash of each removal
  entry of the namespace whose rule had lapsed when it was written (`label_hmacs`,
  `served_counts.lapsed_labels`), read as a principal that holds none, whoever writes it,
  and null where the label state could not be read, where its removals went unread or past
  `label_removals_max`, and past 1,000 entries. Every reader of the namespace lists the
  row, so `audit.list` and `erasure.export` serve its count and hashes only to a reader
  served the counts over the namespace's documents (`served_counts.audit_counts_shown`:
  its label scope keeps every row of the namespace and of its shadow now) that holds every
  entry the row names (`served_counts.listed_served`, judged as `served_counts.served`
  judges a source op's row); a null list, which names an unknown set of entries, goes to
  no reader with a caller. Any other reader reads `documents` null with neither list nor
  `label_hmacs` (`removals.uncounted_delete`), `audit.list` with `row_hash` `''`. A row
  with no `label_hmacs`, which an earlier build wrote, is judged by the reader's label
  state now alone. `namespace.snapshot`'s audit tail leaves the count and hashes out for
  every caller. A page asks the counts decision only for the namespaces of the delete rows
  that list their addresses, so a person's delete marks no answer unverified when the
  label state cannot be read.
- The document check matches such a row by its hashes and answers the keyed hash of the
  address it was given, so it judges the listed rows in the same statement as the reads
  serve them (`audit_repo.list_page`): for a reader not served the counts of the checked
  namespace, or whose label state could not be read, it leaves every listed row out and
  answers `documents_withheld: true` where its filters admit a `knowledge.delete` row, and
  for a reader served them it leaves out each row that names an entry the reader does not
  hold, or whose list is null (`hasAll` over `label_hmacs`). Both are decided from the
  label state alone, never from a row. The dashboard's check and `loom audit document`
  then say that some deletion rows are not shown, not that no deletion was recorded. A
  check on a held document of a native source shows such a reader the hold's deferral and
  not the delete that ran at its release. A person's delete and a sync's retirement of one
  document name one `source_uri` and are matched for every reader.
- Still open: whether such a row exists. A retirement writes one row a page of up to 500
  copies (`ASSIGNED_PAGE`) and a release one a page of up to 500, source and decision, so
  a source whose every copy is hidden from a reader still has rows, a source with none has
  none, and their number steps up every 500 copies. A row an earlier build wrote names no
  removal entry and is judged by the reader's label state now: an erasure of the namespace
  takes its removal entries and leaves its audit rows, so after one a reader served every
  row of the namespace reads the count and hashes of such a row's copies, once hidden from
  it. A row that names an entry the namespace no longer lists as lapsed, or whose list is
  null, is left out of the document check of a reader served every row with no
  `documents_withheld`, since the answer says only what the label state decides, so that
  check answers as if the row were not stored. Each `knowledge.document.removed`,
  `.deferred` and `.purged` row a removal for good writes for a copy, one a copy, and each
  `erasure.hold_wait.finished` row, is read by every reader of the namespace too.
- `knowledge.source.consolidate` counts the copies of several registrations: the
  survivor's, each retiring registration's, and those of the tenant's other registrations
  kept without a reason, which the survivor's readiness counts. A copy read per item lives
  in a mirror under each item's list, which no label state vouches a caller reads, so while
  one of them is read per item the counts go, as every count of a mirror's copies does,
  only to a request that reads every copy (`context.reads_every_copy`: no principal, not
  narrowed to an audience); any other is answered `read_per_item: true`, and its confirm
  answers `VALIDATION_FAILED` with `reason` `read_per_item`. Otherwise it answers the
  counts, and the outcome and refusals they decide, only to a caller whose label scope
  read the removals and holds every lapsed entry of each of their namespaces
  (`served_counts.copies_served`, `LabelScope.leaves_out`); the shadows' label sets decide
  nothing, since no copy is stored there. Both are decided before any count is read. Any
  other caller's dry run reads no copy and answers each count null with
  `counts_withheld: true`, and its confirm answers `VALIDATION_FAILED` with `reason`
  `labels_leave_rows_out`. Removals it cannot judge serve no caller, as
  `namespace_labels.short_scope` refuses: unread (`removals_unverified`) noted
  `label_scope_unread`, or past `label_removals_max` (`summary_unread`) noted
  `label_removals_past_bound`; the confirm answers 503 `label_state_unavailable`,
  retryable. So the labelled rows a per-item retirement leaves served to nobody, which sit
  in any namespace's shadow under labels each item's list decides, are counted, and
  `labels_not_repointable` reads whether any labelled row of the org carries a per-item
  copy a collection-wide survivor holds, only for a request that reads every copy
  ([consolidating duplicate registrations](document-sources.md#consolidating-duplicate-registrations)).

### Health counts

`ops.health`'s `embedding_stubs` and `procedure_plane` checks count rows of
`loom.memory_embeddings`, `loom.memory` and `loom.procedure_runs` under the caller's label
scope, with no version a publication request lets in (`ops._label_scope`): over the
namespace the call names, its readable shadow included, or with none over the whole org,
whose condition reads no derived shadow, so no shadow row counts there.

- A pending stub and an active or quarantined procedure count only where the condition
  admits the row, in the statement (`ops_store.embedding_stub_count`,
  `procedure_plane_health.procedure_plane`).
- A run row carries no label, and a run of a kept version or of a labelled copy is
  recorded under the target's name and the key. So a run counts, with its success and its
  retention pair, where the caller is served a live procedural row of its key, one
  `active` or `conflicted` (`SERVED_STATUSES`), whichever version ran, as a receipt counts
  for a key the caller is served (`receipt_reads._SERVED_KEYS`): the procedure read applies
  the condition in its own `WHERE`, and the runs join the keys it admits by target and
  key. A key whose every row is hidden counts its runs as a key with no such row does, a
  deleted or superseded procedure's: for no caller.
- The packs are calls, counted from their ledger rows. A pack that touched a labelled row
  keeps no arguments (`args_withheld`), as every reader of the ledger sees it, so it counts
  among the packs and shows no procedure.
- The condition applies after the merge, so the rows both reads take grow with rows the
  caller is not served. The request's store figures are decided by the scope and the org's
  label state before the reads, whatever they find (`request_work.decided_scope`).
- A label scope that cannot be read counts neither: both checks answer `warn` with
  `data.read` `unread`, as a reach that cannot be read answers
  ([`ops.health`](../operations/monitoring.md#opshealth)).

### The request ledger of labelled rows

A request's row in `loom.agent_events` is filed under the namespace the request names, the
target for a shadow row, and its readers are the target's, `erasure.export`'s `agent_events`
section among them. Its `memory_key` and the identifiers, digests and answer fields of its
`args` would name a labelled row the request touched. So the row of a request that wrote,
removed or was served such a row keeps no payload (`request_work.args_withheld`,
`ledger.emit_agent_event`), as the row of an op that retains no payload does: its op, run,
timing, outcome and spend stay, its `memory_key` is empty, and of the request's work columns
it keeps the numeric counters and waits, its stage timings and the vector legs it ran, how
its idempotency key answered it and the writer rule and kind of its label, closed words and
figures that name no row
(`event_args.private_work_columns`), never a marked or covering section, which names a
document's address, nor the cut of its reply. Its `args` hold `args_withheld = "true"`. The
row of an op that retains no payload and touched no labelled row keeps every work column.

A request whose statements read rows its caller's labels may hide holds its store parts
back (`request_work.withhold_store_parts`), such as `memory.list` with `instruction_state`
and `memory.instructions_sync`, which read the instruction-file refs of memories the caller
is not served. Its `Server-Timing` has no `ch` or `pg` part, and its row, payload-free or
not, keeps none of its statements' figures and holds `store_parts_withheld = "true"`
(`event_args.request_work_columns`). `cost.summary` reads that entry: the CPU of the
request's statements, which carry its call tag alone, counts only for an org admin of the
org (`usage_measures.compute_sql`), since a viewer could otherwise read what the hidden
rows cost
([held rows](../guides/debugging.md#1-capture-the-requests-ids)).

A request whose read scope is narrowed to a user or a session, one under an audience that
narrows its reads and one whose read scope does not resolve hold their store parts back too,
whatever they read, decided once as the transports resolve the scope (`gates.read_scope`),
before any statement of the handler, from the scope alone. The hold covers the whole
request, so it also covers what the transport read before the gate (the caller's
authorization, its rate tier, a bot's cost); a request refused before the gate keeps those
figures. The MCP primer renders the caller's profile under no op gate, on every surface that
serves it, `loom_activate` and the `loom` prompt among them, so it holds them back itself
before the render for a token that reads below the whole namespace
(`mcp_primer._profile_section`). `loom.memory` and the tables beside it sort by agent before
user and session, so the granules that hold the caller's rows hold other users' and
sessions' rows beside them, and a read that keeps to the scope by a user or a session
condition reads those too: no condition prunes inside a granule. Whatever such a request
reads, a list by recency or by score, its counts and its change watermark, a key read, a
search leg or a decision read, the rows and bytes it reads can grow with another user's row
in those granules while its answer stays the same. So its row keeps none of its statements'
figures and holds `store_parts_withheld = "true"`, `cost.summary` counts its compute for an
org admin alone, and its `Server-Timing` has no `ch` or `pg` part. A request that reads the
whole namespace keeps its figures where its label scope and the org allow.

A request touched a labelled row when it noted one (`audit_label.note`, the same rows an
audit row takes labels from, `request_work.note_labelled_row`) or when its served record
holds a shadow row, a row that carries a removal, or a row whose namespace could not be read
(`request_work.Served`). A working-memory block is noted as a labelled row with no
identifier: the labelled head a write, a refused replace or a delete is served marks the
request, and so does the block a write stores labelled. A head hidden from the caller is not
noted, since the caller is served none of it, and the versions a keyed write or delete
leaves behind unannounced are not noted either, so the caller's row keeps its own key. A
target row a read served without selecting its label columns (`fallback_targets`) does not
count: the record cannot tell whether it carries a removal, and counting it would empty the
row of nearly every plain read. A row of another kind the request emits, such as
`memory.ask`'s deferred consistency verdict, carries no argument of the call and keeps its
closed label.

A keyed call answered without running its handler follows the call its key first answered. A
call sent with an idempotency key on an op that replays may resend a call that touched a
labelled row, and nothing tells until its key's store answers. So in an org that may hold a
labelled row its row keeps no argument until then (`gates.key_sent`,
`request_work.note_repeat_unknown`): a refusal before the key is read, by a check before
authorization (a misspelled or invalid argument, session protection, a private address, the
audience), the rate tiers, the bot's cost, the admission or the history policy, keeps none,
nor does a call whose store did not answer or whose answer is rebuilt from a commit that was
erased, nor one refused because its key's first request still runs or the key was sent with
other arguments (`request_work.note_repeat_unknown`). An org may hold a labelled row when it
holds a label set under a shadow, live or removed, or a removal entry, or when a set stored
in it moved the org's watermark of label sets (`namespace_labels.may_hold_labelled_rows`):
each set and entry is stored before the first row that carries it, so an org whose label
settings were removed after labelled writes still holds them. An erasure of a namespace
takes its label state with its rows. A user erasure takes the label sets that hold the
user's person entry in every shadow of the org and leaves the rows that carry them, so the
watermark counts too: no erasure takes it (`loom.acl_versions`, or `loom.cache_generations`
under the Postgres authority), and an org whose last sets a user erasure took still may hold
a labelled row. Each process keeps the answer until a set stored in the org moves its
watermark, and its copy of the org's removal summary as reads keep it; an answer that cannot
be read counts as a yes, warned of once and read again after a watermark poll interval. The
transports note the key and read the org the token acts in once the token is verified and
the early charge and the org's slot have passed (`gates.key_sent`), whose refusal rows, like
HTTP's unparsed body, keep no argument and carry no mark. That answer holds for a row filed
under the org read (`request_work.args_withheld`). A token that names no org (`*`), and a
platform admin's token that acts in another org than its own, have the call's org read once
it is known (`gates.note_key_org`, at the start of `gates.authorize`), and such a call keeps
no argument if refused before then, since its row is filed under the org it acts in,
whatever the token's org holds. In an org that may hold no labelled row, a keyed call's
refusal row keeps its arguments as a call's with no key does. Two answers can lag: the org's
first label set is stored inside the handler of its first labelled call
(`labels.record_write`), so a resend of that call refused while it runs, as
`IDEMPOTENT_IN_PROGRESS` or by a rate tier or the history policy, reads no set on every
process and keeps that call's `memory_key` and argument digest, once per org; and a process
that kept a "no" before the org's first set was stored keeps it until its watermark poll, or
until the grant cache's TTL (`grant_cache_ttl_seconds`) when the watermark write that
announces the set failed: `labels.set_stored` logs it and goes on, and a retry of
`labels.record_write` finds the set stored and announces nothing. Such a set leaves no
watermark, nor does a set the first boot under the Postgres authority copies from ClickHouse
(`label_state_boot`), so once a user erasure takes it as the org's last set, the org answers
no while rows that carry it remain. The stored answer records whether the call touched a
labelled row (`touched_labelled` in `loom.idempotency`, under either authority), and when it
did, every resend of the call keeps no payload once the answer is read: its replay, a resend
the answer's admission or its run's record refuses, and one that runs as a call with no key.
An answer rebuilt from what an earlier send committed under the Postgres authority is judged
by the rows it committed: it touched a labelled row when one is stored in a shadow or
carries a label set or a removal, when the memory journal holds no row object to read them
from, and when it names no revision. A key the store answered with no stored answer runs its
handler, which notes what it touches. An `assistant.ask` refused because an answer with its
turn key runs or completed keeps no argument either, since its marker does not record what
that answer read, in any org. Every row whose arguments are withheld carries
`args_withheld`, a refused call's with `success = 0`.

A history policy leaf that compares arguments (`args_equal`) cannot tell whether a row
whose arguments are withheld is the call it asks about, unless the row keeps every argument
the leaf compares: a withheld row keeps its closed labels, such as `hook_event`, and is
judged by them. The leaf counts the rows with `args_withheld` in its window that meet its
`success` condition, that its predicates did not match and that lack an argument it
compares (`policy_rules.compile_leaf`), and its verdict is unknown when they could change it
(`history_policy._settled`): a `formerly` leaf with no matching row, a `count_within`
leaf whose comparison could give another answer for any count from its matching rows to
that plus the withheld ones, and a `not_since` leaf, whose anchor or awaited event a
withheld row may be. A `formerly` leaf with a matching row holds, and a `count_within`
leaf keeps its verdict when every count from its matching rows to that plus the withheld
ones gives the same answer. An unknown verdict fails closed: an enforcing rule refuses the
call ([history policies](../features/tasks-and-decisions.md#history-policies)). A leaf
that compares no arguments counts the row.

A withheld row counts against every key of its op, since nothing in it names one. One
refused keyed call in the window leaves a `formerly` leaf with `args_equal`, no `success`
condition and no match unknown for every key until the row leaves the window, and a
`count_within` leaf within one call of its bound likewise: `forbid count_within` with the
same key `gte 2` over one plain call and a retry refused while that call ran is unknown,
and refuses, since the retry may be the second call. In an org that may hold a labelled
row, such rows come from every resend answered `IDEMPOTENT_IN_PROGRESS`, which `loom memory
import` sends in a loop until its first send's answer is stored, from every keyed call
while the idempotency store does not answer, and from every keyed call a rate tier, the
bot's cost, the admission or the history policy refuses; the Python SDK sends a key with
every call that is not read-only. A refusal the history policy gives over such a row is
another one, so a leaf with no `success` condition can keep refusing until the rows leave
its window. A leaf that judges writes and asks for `success: true` counts none of them.

The row stays listed to the target's readers, with its key empty: it still tells every
reader of the target that some request touched a labelled row, when, from which agent and
token, with what outcome and at what cost. That leftover is accepted. The ledger is the
namespace's record of the calls made in it: its spend, its budget caps, its rate checks
and its history policies read the row, and a row filed elsewhere or dropped would hide the
call from the administrators who pay for it and let a caller step around those limits.

### Recording the labelled rows a run read

A served row adds its label to its run's record (`request_work.note_served_row`): a shadow
row each entry of its label set (a person entry at incarnation 0), and every row the
namespace of each removal entry it carries. A read whose statement did not select the
label columns records what any row of its namespace could carry: on a shadow, every set
the request may read there; on a target or shadow, every removal of the target's summary.
On a capped shadow, whose statements judge its sets in SQL, a set the loader did not read
records every entry the request held there, which that set is made of; a bot's form of the
person the request reads as, held by its prefix, is recorded as the person's plain entry.
A reply whose handler noted no row records, for each shadow the request's label scopes
admitted, every set the request reads there, which over-records and never under-records.
Those shadows are those of the reads the reply may serve from: a count beside its rows
notes none (`request_work.uncollected`), and the marks read `knowledge.get` starts before
it knows which row it serves notes them only once the answer serves the row at the address
([reading labelled rows](#reading-labelled-rows)). The work a write or a delete runs apart
from the request on rows its caller is not served (`labels.remove_unserved`, a document's
removal under the other name) takes the label scope of the namespace the call names, which
the call's own read takes over any key or address, so it adds no shadow. A reply whose
answer holds no row records none of them: a `memory.get` or `knowledge.get` that found
nothing, a `memory.search` or `knowledge.search` with no hit, an empty
`memory.list` page, a `memory.bulk_get` whose keys all answer missing (for another time,
each entry `found: false`), an empty `memory.export_evidence` page, an empty
`memory.history` page or `memory.timeline`, a `memory.related` that found no source, and
the reads a coding agent makes on its own: a `memory.for_file` with no hit or document, a
`session.brief_get` that found no brief, a `context.pack` or `profile.render` with no
section, a `memory.backlinks` that lists nothing, and an empty page of
`session.brief_list`, `memory.proposals`, `conflicts.list` or `memory.suggestions`, whose
counts and keys serve no row. So does a `memory.set` whose answer names no other row: no
peer, no earlier note, and no row it merged into or duplicates. A `memory.get` miss that
names the user who holds the key
records that row as served, since its hint is read from it, and a `memory.related` whose
source holds no entities records that source row, since its reason says the row exists. A
row a shared read serves beside the reply's own rows, as the citation check's document
rows (`request_work.note_served_aside`), adds its label and its namespace as a noted row
does but is not a row the handler noted, so a reply that noted none still takes the
fallback above. A decision a reader is served (`decision_targets.reader_view`) notes so
the rows that make it readable, the record whose text it serves and an active record's
writer's row of any type when the reader's label scope admits that row, a decision of
another namespace or of a derived shadow included
([decision lineage](decision-lineage.md#a-decisions-version-and-digests)). A stored answer
keeps the namespaces its handler noted as its own alone: its replay records such a row's
namespace through the check that admitted the handler there, which the citation check's
gate keeps for it (`authz.note_admitted`), with what any row of it could carry. An
evidence export notes each chunk it serves with the label columns of its row, and a digest
or a typed link as a row of its namespace, a link with the rows read at its ends
(`link_ends.judged_ends`), whose writer may have drawn its explanation from them. A links
answer notes each document it serves with the label columns of its head, a link with the
rows of the node that lists it, of its other end and of each
item that asserts it, and a node it lists with the rows of each link its degree, cut and
state count, as a page that replays the walk does for each node it reads and does not list
([links](links.md#resolution-and-visibility)); when a derived rule runs it notes the rows
of every link the walk served, and a derived rule that warns of a bound or a hub, or that
a later wave follows, those of every link its reads gathered. The code plane's closure,
the bisect's causes and a decision chain note the rows of the items asserting each link
they serve, a cut chain those of every link it read and found past a node's read and of
each such link's end that is no decision, a search's link filters the rows they keep or
leave out documents by ([filters](links.md#filters)), an entity suggestion page each
mentioning item it shows, and a decision's dry run each mentioning item it read that the
caller may read. `memory.related` notes its source row, whose entities the answer
serves, and each match it serves, each under the namespace it is stored in and with its
label columns, so a match or source in the derived shadow records its set.
`session.brief_get` notes the head of the brief it finds, whose fields every answer of it
carries, a deleted brief's and a missing revision's too, and the revision it serves, and
`profile.render` each section it serves, with their label columns: a profile reads every
section the caller's check admits under a wider scope than the request's rows, whose sets
the record would otherwise take. `memory.chain` notes each row it serves under the
namespace it is stored in, with its label columns: a node's rows, a decision end's, the
decision row a version is shown on, the ends of each pending suggestion, each version a
row's facts are read from, the older version of its id under the other name that cuts it,
and each writer record a hypothesis's stated status is served from, which carries the
removals its writer's row had when it was written. It notes each experiment an assessment
counts too, though the row's own label covers it (`record_kinds.assesses`). A node's row
in the derived shadow thus records its set whatever other namespace the chain's decision
links reach. A key's rows are read under both names, and a person's kept version stored
under the shared row's identity keeps that row's `memory_id`
([kept versions](#kept-versions-and-sharing)): a node shows the one of the two the reader
is served, the newer, a tie to the target's. A row's versions and kind states are read by
the name it is stored under and its id. An older version can carry a set the row no longer
does, the kept one after a share or a person's labelled revision, or a wider one after
`governance.declassify`, so the record notes each version the row's facts are read from
with its own label columns. Each name's list of an identity is judged, cut and timed
apart, so a version the reader cannot read under one name, such as another person's kept
version or its redaction, changes nothing of a row under the other. A version of the id
under the other name is none of the row's, and a row reads as cut short, naming no writer
of a claim that may have started before it, when its own list was cut or its id holds an
older version the reader can read under the other name, which the record notes with its
own label columns. That oldest version comes from a read of every version of the
identities, so it holds past the ladder's limit, and how many versions the reader cannot
read sit under that name changes nothing. The seed's decision and a version's own
statement and stamp are read without those columns from a decision's records and its
writer's row, which are kept in the namespace itself and carry removals alone
([decisions](#decisions-and-user-corrections)), so each records that target's removal
summary. Each such fallback is counted once per namespace on each reply a run's record
takes, a person's run as well as a bot's (`run_reads.recording`), by kind (`shadow` or
`target`) and by the op that served it (`loom.run.reads_label_fallback{kind,op}`). Every
op whose answer lists its items for receipts (`records_receipts` with an item reader)
notes each item by namespace alone, without label columns (`read_receipts._note_items`),
so its reply takes the fallback for each namespace an item names, beside the sets its read
noted, and those counts keep the rate above zero. So do a links read's replacers, an
accepted over-record: one in a namespace whose rows the label condition leaves none out,
where the label check reads no columns, or one revised between that check and its titles
read, is noted without them (`links_read._row_label`). Four causes count past them, and
`op` names the op to look at ([monitoring](../operations/monitoring.md#watch)): a read
outside the receipts wrapper that serves rows without selecting the columns; a receipted
handler that notes a served row without them in a namespace no item of its answer names;
a replayed stored answer, which keeps no label columns of its rows and records the
target's fallback for every namespace it names, and the shadow's where the request reads
sets there; and a handler that noted no row for an op whose answer fields
`run_reads._SERVED_IN` does not list, whose reply takes every admitted shadow's fallback
even when it served nothing. A set or summary that cannot be read refuses the record,
which fails closed as any record does.

MCP lists `labels` on the memory and working-memory writes and hides `derived_from`,
`derived_from_run` and `derived_from_complete`; the coding listing, at its ceiling, leaves
out `labels` on `memory.set` and `working_memory.set` too, and a call that sends it is
still served: the refusal of a bot's undeclared write that read nothing names `labels`,
which the next call sends unlisted. Over MCP the `derivation_required` refusal names only
`labels`.

## Per-item entries

A label can carry per-item entries: the mirrored documents its row was derived from, each
named by its mirror and source URI (`label_scope.ItemRef`). Such a row is served only to a
request that every item's current access list admits, as a read of the item's mirror
admits its copy. [Per-item labels](per-item-labels.md) states why, what the protection
covers and the alternatives not taken.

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
copy, the reader who derived it among them. A read narrowed to an audience, or one whose
per-item scope serves no item (`server/core/per_item_scope.py`), gets a plan that admits no
item, except a request that answers with its own rows and no item (`include_per_item:
"own"`): its items are checked as a request that serves them checks them
(`namespace_labels._readable_item_sets`), and each set whose items are all admitted is
read on the reader's own rows alone (`LabelScope.own_only`, below). Such a request first
asks, in one statement over every version of the shadow's memory rows, which of those
sets hold a row its writer wrote (`namespace_labels._holding_own_rows`), and loads and
checks the items of those alone: no other set serves it a row. Under the Postgres
authority, and when that statement fails, every set is checked. A set the request already
asked of for that writer is answered from what it found. That check runs under a scope
that checks rows' items alone (`PerItemScope.checks_rows`), so it marks no mirror read. A
request that serves no item and counts what it leaves out (`include_per_item: "own"` or
`false`, the bulk and recall defaults), to an op whose answer carries the count
(`content.PER_ITEM_ENTRY`, which the transport binds as `per_item_scope.answers_entry`),
also checks the items of every set, as a count reads the copies it leaves out
(`ReadPlan.check_left_out`), serving and marking no copy, except in `memory.list`, which
counts the rows it leaves out themselves (`per_item_scope.counting_listed_rows`, [access
lists](access-lists.md)); a copy past its source's recheck age, which only a live recheck
admits, is not admitted. An op whose answer carries no count runs no such check: one whose
output has no `applied`, such as `memory.for_file`, `session.brief_get` or
`memory.backlinks`, and one that counts nothing, such as `knowledge.get`. That check only
counts: the documents of each set it admits join the scope's `left_out`, since the
request's rows leave out that set's other writers' rows, or every row, and it lets no set
in. A set it does not load or check within the bounds below names no count, and is not
counted in `loom.labels.per_item_check_capped`, since the check refuses nothing. Its loads
charge an item rows bound of their own (below). Its answer is kept apart from the
request's other checks of items (a task line's, a write's), and it takes what a check of
the same request that serves items already found of an item instead of reading the list
again. A read that counts what its request leaves out binds a scope that serves every item
and row (`per_item_scope.checking_rows`), so its sets are read, and their items checked,
as for a request that serves them; under a request that serves no document, that scope
notes none of its sets that carry items on the run's read record, and the read notes each
row it serves with its own set. A set is readable when every item is admitted: it joins
the shadow's readable sets, and `LabelScope.per_item` names it. A set whose items are all
admitted, but some only past a collection limit that refuses the caller
(`item_check.check` answers those apart, [collection
limits](access-lists.md#collection-limits)), is read on the reader's own rows alone:
`LabelScope.own_only` names it, and it renders through the own term, bound to the
request's writer (`LabelScope.own_actor`), on a read that names the memory table
(`table="loom.memory"`) or its history (`loom.memory_versions`), or one of a memory row's
search documents
(`loom.memory_embeddings`, `loom.memory_chunks`), which binds the writer to the memory row
a document is of, by its key (`label_scope.OWN_ACTOR_KEYS`): a chunk matches its row in
either spelling of an anonymous user or session, and a key's point-write chunk, stored
under the key's own session, matches by its agent, user and key alone. Every other read
leaves its rows out, and its read of the names alone (`key_sql`, `read_names`) without the
table prunes a shadow that only those rows, or a requested version, are read in; an
`argMax` read that tests the condition after its grouping selects the newest version's
writer (`/*newest_writer*/`) beside its label columns while its own term tests the writer,
and `fill` refuses such a read on a table that names its writer without that place. A read
of one of those tables that names none reads fewer rows than the caller may read, never
more. The history (`loom.memory_versions`) names each version's writer as the heads do, so
its reads render the own term too and judge each version by its own writer:
`memory.history`, the reads at another time and `memory.changes`, the upstream ladder, and
a search at another time, whose as-of set, words leg and vector legs read the reader's own
rows as today's legs do. The vector leg at another time ranks today's search documents, so
it judges a key by its current head's writer, as by its current head's label set: it may
miss a version the reader wrote under a key another writer now heads, which the words leg
still finds. The sets a reader's own rows hold are loaded from `loom.memory`
(`namespace_labels._holding_own_rows`), so a set that only versions a merge has since
replaced held is not loaded, and the history's versions under it are not served to their
writer. Where the namespace's history starts and whether a time is before it are read
under the whole condition on each version, with its writer (`past_time.oldest_version`,
`before_retained_history`), as are the reduction that names a list's keys at another
time, the reads that end a `memory.changes` span and name the keys it touched, and the
check that decides whether a state leg runs, so none dates a history, names a key, ends a
span, or runs a leg, for rows the request may not read alone. A read at another time
decides each key under each name apart, so another writer's own row in the shadow changes
no answer under the target. `tests/unit/test_memory_label_table.py` checks each condition
rendered in the function that holds the read's `FROM`, or in a helper of it that reads no
labelled table itself. It sees the table a call names, not the `FROM` a condition is
rendered in, so a read that also renders a condition over a table with no writer column
names that table only where the check lists the read with it (`BESIDE`): the record
history start names `loom.memory_record_versions` for its record tables and `loom.memory`
for its writers' rows, the active decision records name `loom.memory_records` beside their
writers' rows, and the decision changes name `loom.memory_record_versions` beside the
rows' history. It lists as naming no table the reads of the promoted copies
(`loom.shared`) and their vectors, which carry no label and no writer; the review queue's
read of the decision rows and their records, which renders one condition for both, since
a record names no writer, and leaves out no row of the caller's: a set read on the reader's
own rows alone carries items, and neither a decision's row nor its record carries any. A
record is stored in its namespace, with no label set or the label of its writer's row
there, and a row there carries no items. A kind's or a decision's row stored apart is
refused, memory.move's too, which marks the row it writes a kind's (`move._renamed`), and
so is a decision's, a review's or a record's text drawn from per-item reads. It also lists
the consolidation candidates, read under per-item `none`, which leaves out every row whose
label carries items, the caller's own too, since a summary's label carries no items and
its text would reach readers an item's list refuses. A labelled output's cited items are
read per kind: the memories' heads under the condition rendered for `loom.memory`, which
the check lists among the functions that render a condition another function's statement
runs, and the documents' under one that names no table, since a document names no writer.
It lists each helper that renders for another table than its caller's read with each read
that calls it, so a new caller is checked, and a function that renders a condition another
function's statement runs, or judges rows another read fetched (`admits`), with the table
it renders for. It does not see any other such function, nor a helper called as a method
(`self._x()`), which its call graph does not resolve. An answer that could not be
verified, a check that fails and a process with no check installed admit nothing, and an
unverified answer marks the reply the server's. A request loads at most
`LABEL_ITEM_ROWS_LOADED_MAX` (20,000) item rows for the rows it serves, and checks only
the items it loaded: in order, a set it has not loaded
counts its `item_count` once its load succeeds and one it loaded counts nothing, and a set
that does not fit is refused and `loom.labels.per_item_check_capped` counts its label
sets, and the reply's per-item count names no number (`left_out: null`), since the rows it
left out were checked by no one. A check for a count alone loads within a bound of its own
of that size, so a request loads at most twice that many item rows for its reads. The
filter that decides which audit rows a page serves builds each label scope with both
bounds of its own (`namespace_labels.item_loads_apart`) while the scopes it built for the
request have loaded fewer than `LABEL_ITEM_ROWS_APART_MAX` (40,000) item rows in all, a
tally kept on the request's item memo, so a request that binds no work bag, as an evidence
pack's stream, keeps it too. The build that reaches that adds at most both bounds again,
and a scope built after it loads within the request's own bounds, so a request that pages
audit rows loads at most six times `LABEL_ITEM_ROWS_LOADED_MAX` (120,000) item rows. A
page of `audit.list` ends at the first batch whose filter built a scope past that bound;
the pages of an evidence pack's audit file cannot end early and read on within the
request's own bounds ([audit rows of labelled rows](#audit-rows-of-labelled-rows)). A set
either kind of load loaded costs the other nothing, and a count in one scope of a request
(a pack's section, a search's leg) never refuses the caller's own rows in another. The
tasks of one request share those bounds and the memo, which is bound with the principal
(`context.set_current_auth`): one loads and checks at a time, so two scopes built at once
load and check each item once, and a principal bound another way, as a probe binds its
viewer, gets a new memo on each call that is kept nowhere. The check itself reads under a
`none` ceiling, so it never loads items again. The check runs before any statement, so no
page, count or cut sees a refused row.

A read's `per_item` keyword (`per_item_scope.Rows`) says which of those rows it lets in:
`admitted` (the default) every readable one, `none` none, and `own` only those the reader
wrote (its `actor`, on a table that names the writer or on a memory row's search
documents, by their row; elsewhere `own` reads as `none`).
`label_scope.per_item_ceiling` bounds every read inside a block, and under a `none` ceiling
the loader loads and checks no item, so its scope is kept apart from the request's others.
The rows the request's per-item scope serves (`PerItemScope.rows`,
`per_item_scope.rows_served`) bound every read of the request the same way, and a cached
answer keyed by a scope that holds sets that carry items, the only rows the bound decides,
keys on that bound too (`LabelScope.cache_key`). It keys on the request's writer only
where the own term binds it, under `own` or beside `own_only` sets, so readers who hold the
same sets under `admitted` share a cached answer. A request that serves none of those rows
and counts nothing checks no item. One whose rows leave rows of those sets out, the other
writers' under `own` and every one under `none`, holds their items in its scope, and each
read that takes the scope counts them (`LabelScope.left_out`): an earlier release's
client's keyed read, which serves the caller's own rows of the items its check admits, and
a request whose items are `none` that counts, whose check reads each list as a count does.
A write's own-writer clause is no read: under any ceiling it lets in every shadow row of
its writer, so the writer may revise or delete it.
Past `SHADOW_IDS_BOUND_MAX`, and on a capped shadow, the subquery reads only the sets that
carry no items, and the checked per-item sets are bound beside it, since no statement can
run an item's check. So the loader takes at most `SHADOW_IDS_BOUND_MAX` sets that carry
items from one shadow, the first by id, and refuses the rest unchecked, counted as the item
bound counts them; a set that carries items and that the loader did not read is never
served. A fetched row judged by its entries there (`label_scope.admits`) is kept only when
its set's id is that of its entries alone, which no set that carries items has: both label
set stores refuse such a set under any id but its `label_identity`.

A person entry has a kept form, `user:<p>#kept`, held as `user:<p>` is held.

Some surfaces cannot run the check for whoever reads them, and each decides by the row's own
namespace, never by the label state: every labelled row lives in a shadow, and a shadow's
name is reserved. The SQL surface's views serve no row of a reserved name, and the
memory history view leaves out every version of a key whose newest version in its
namespace is a deletion while the namespace's shadow holds the key live: the tombstone a
revision stored in the shadow leaves on the namespace's version
([SQL surface](../reference/sql-surface.md#rows-drawn-from-documents-with-their-own-access-lists)).
No webhook is registered on a reserved name, and `webhooks.announce` drops a change in a
shadow before it reads the registry, so it raises no event and reads nothing for one; that
tombstone is written unannounced. A disclosure that moves the row to its target announces
it there ([disclosure](#disclosure)). The pull request block (`decision.pr_block`) and the
instructions plan (`memory.instructions_plan`) read under `per_item_ceiling(Rows.NONE)`:
their text is published to readers no check ran for.

## Per-item reads and attribution

A content read that serves a mirrored document records it as an item read
(`request_work.note_served_item`, which `read_receipts.note_document` calls for a document
of a mirror), and so does a served shadow row whose label set carries items: the record
takes that set's items as the read loaded them. A copy a search hit or a stack entry
serves under its original's namespace and address is recorded at the mirror row that
stores it. `source_documents.get` records the copy it reads for `knowledge.get`,
`knowledge.outline` and `knowledge.synthesize`. The record may hold more than the reply
serves, never less: a search records each copy it ranked for its page before the page is
cut, and `source_documents.get` the copy it read before its caller's own checks, so a
write after the read can be kept for a copy the answer left out. A read that only counts
or checks an item records nothing: a report's target reads a copy through
`source_documents.get` with `serves=False`, which notes neither the copy nor its mirror,
and a write's label reads the head of a copy the write cites
(`document_reads.readable_heads`) without noting its mirror. `GET /v1/knowledge.download`
is served outside the op gate and records no read, a copy's or a namespace's, so a write
after a download is not attributed to what it served.

Each item read is a `run_reads` row of kind `item`, `namespace` its mirror and `item` its
source URI, written in the statement that records the reply's namespaces, under each key
that holds it:

- the request's run, when its reads go under it, and the MCP session's run, when its begin
  row names the caller's family or cannot be read (a bot's token run key holds no item).
  A session run with no begin row yet gets one in the same statement, as when it is the
  request's run. The session run is looked up only for a reply that may have served an
  item;
- the reader's writer identity key, `wid:<identity>`, built only by `run_reads.writer_key`:
  `ses:<sid>` for a sign-in session (a dashboard, CLI or OAuth client login),
  `bot:<family>` for a request that follows the bot rules, its run family being the bot's
  subject (`bot:sa:<name>`; a bot's own, delegated and acting-for tokens share it), and
  `tok:<jti>` for any other token.

A row names the person the read was made as (`reader_person`: the caller's own person,
the person a delegated or strict acting-for read reads as, `''` for a bot reading under its
own roles), the person a delegated or acting-for read was made for (`delegator`), and the
audience; `subjects` holds both people, so a user erasure finds the row. A process writes
an item row under a key, for one context and reader (the session, by the namespace the
request named as its own, and the `subjects`), again once 300 seconds have passed under a
run, as it writes the run's namespace rows again, and once an eighth of
`labels_token_run_window_s`, as the setting stands at the read, has passed under a writer
identity key, so the newest read that key holds is never older than that. A user,
session or person erasure moves the org's watermark of runs' reads, so a process records such a read
again once it hears of the erasure, as it does a namespace row. A namespace erasure or a
document purge that deletes an item row moves no watermark: a read after it, in the same
context and for the same reader, is left out of the record until that interval has passed
in the process that serves it, for up to 300 seconds under a run and for up to an eighth
of the window under a writer identity key. ClickHouse keeps every row, and a read takes an
entry's newest `first_read_at` across its readers. Under the Postgres memory authority the
item rows go to `run_read_items`, whose primary key holds the item, the person, the
delegator and the reader, in the transaction of the namespace rows, and a repeated read
moves the row's read time and expiry forward. Each reader keeps a row of its own in both
stores, so the erasure of one leaves another's read. An item row whose key Postgres cannot
index, as a long source URI makes one, is not written there: an `item_incomplete` marker
under its key stands for that read, and the reply's other rows land. A stored answer
replayed for an `Idempotency-Key` records the documents its first call served, which the
stored answer keeps (`served_items`), as that call recorded them.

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
  key in a read of their own with no chain: one statement for their rows, then one for
  their markers. So a person's content write outside a run (from the dashboard, the CLI
  or an SDK) sends those two statements, one after the other, on every write: no other
  statement of such a write reads where its item reads are recorded.

Each of those reads, and the read of a run the write cites, takes the separate marker read
(`run_reads.marked_reads`) for a write of an op that stores content: a level's rows are
read at sequential consistency, which does not see an `item_incomplete` marker written by
a plain insert while the quorum was lost, and the marker read, at plain consistency,
does. A write after a read whose items were lost then is held, never stored without them.

A read with no chain (a token run's, or the keys of a write in no run) reads no begin row,
which none of its callers uses.

A row or marker under a writer identity key counts only when it was written within
`labels_token_run_window_s`, which both statements bind: an older one is not returned, not
counted toward the rows one level reads, and cannot mark the record incomplete. Such a row
expires seven days after it was written, the longest the window can be, or sooner under a
shorter `run_reads_retention_days`: a window raised after a read still finds it, and the
key keeps no read that no window can count. A run's rows count at any age while they are
kept. One level reads at most 20,000 item entries with their `item_incomplete` markers
and, apart from them, 20,000 other rows: item entries past their bound mark the items
truncated (`items_truncated`) and never the namespaces, so a bot whose writer identity
read many documents across its users is not refused `label_too_wide` for them.
`labels.item_evidence` gathers what attributes a write from the records its label
computation loads, its run's, its token run's and its cited run's (`derived_from_run`):
each item entry, the keys whose `item_incomplete` marker was read, whether item entries
were truncated, and each read row of a mirror with its key and first read. A process
below `PER_ITEM_MIGRATION` records no item for the reads it serves, and keeps every
process of its deployment from recording any while it is live, so a read may have
recorded no items until that process's newest beat and a margin of two live windows and
the shutdown drain (`run_reads.unrecorded_until`, read from `instances.read_below` at most
every 30 seconds, and only for a write whose records hold a mirror read). Two holds
follow, each answered 503 `derivation_pending` with nothing stored:

- A run's hold lasts as long as the run's record. A run key of the run's, the cited run's
  or the MCP session's run's record lost item reads, or the run read a mirror whose items
  its record may lack: one with no item entry of that mirror under the same run, or one
  first read by that time, whatever entries the run recorded since. An item read in
  another run, or under the writer identity key alone, does not cover the read, since a
  read records its items under the run that holds its read rows, and an entry recorded
  later says nothing of the documents an earlier read served. No resend passes: the
  refusal is not `retryable`, sends no `Retry-After`, is classed `configuration`, and its
  `next_step` says to write from a new run that neither continues nor cites such a run,
  and from a new MCP session when the MCP session's own run lost them, since every run of
  that session reads it.
- The writer identity's hold lasts until the reads leave `labels_token_run_window_s`.
  Its key lost item reads within the window, or a bot's token run read a mirror first by
  that time while the time is within the window. A token run records its items under its
  writer identity key, whose entries count only within the window, while its read rows
  outlive it, and under the Postgres authority a repeated read keeps its row's first
  time: a read first made by then may stand for a later one within the window that
  recorded no items. A token run's read first made after that time recorded every item
  of it the window holds, and once the time has left the window every read within it
  did, so a token run's mirror read then holds nothing and only the item entries within
  the window attribute the write. A new run does not pass it sooner: the refusal stays
  `retryable`, and its `next_step` says so. Its `Retry-After` is the seconds until that
  time leaves the window, or for a lost read until the key's newest marker leaves it; it
  is the whole window when that marker's time cannot be read. After an upgrade from a
  build below `PER_ITEM_MIGRATION`, a bot whose token run read a mirror before the last
  such process stopped is held on each content write for up to the window and the margin
  after that process's last beat.

A beat that cannot be read holds the write 503 `derivation_pending`, retryable after 5
seconds. While some live process records no item entries (`run_reads.items_recorded`) no
read has one, so no mirror holds a write this way: a write of an op that stores content
whose label gathers mirrors, none of them one its `labels` declare or its `derived_from`
names with no item, answers 503 `OVERLOADED`, reason `rollout_incomplete`, and waits for
the rollout; any other write whose label gathers a mirror is refused 422
`derived_from_mirror`, as a build without per-item writes refuses it.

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
token's creator, a delegation's), when one of its item entries was read as that person, or
when it holds items its request reads as it writes: those its `derived_from` cites, or
those of the version it revises, which was served to it. A bot's own write and a service
token have none. The readers of the last two rows are read only when no row above them
holds (`labels.needs_readers`): the people granted read on the target or a collection
above it, directly or through a group (`identity.app.readers.people_reading`). A grant to
everyone, the public or an agent, a group that holds a group, more than 5,000 people and a
failed read leave them uncounted, so not all are admitted.
`knowledge.app.item_check.check_for_readers` checks them against every item's list from
one read of the evidence that does not depend on the reader and one batched read of their
identities and of the lists' owners, each read as the handle its address is. That read
takes two statements per form field's worth of their subjects, never one per person or
owner, and the 5,000 people above and the items' owners bound it. An item of a source that
is not a shared-credential mirrored one, or whose listing is stale, admits nobody, and a
failed read admits nobody. The entries of one bulk call that share their items, person and
requested outcome are settled once, and the id of an item set they share is read once.

- labelled: stored in the target's shadow under its entries and items; a reader is served
  it only when every item's list admits the reader.
- kept: the kept entry `user:<P>#kept` joins its entries, and it is stored as P's row
  (`user_id`) in the target's shadow, served to P alone.
- withheld: the kept entry of its writer identity (`user:bot:<family>#kept`,
  `user:tok:<jti>#kept`, `user:ses:<sid>#kept`) joins its entries; `entry_admitted`
  admits that entry only for a request of the same writer identity (`AdmitContext.writer`),
  under any audience, so it is served to that writer alone.

A settled label holds at most one kept entry, the outcome's own: every kept entry the label
held is dropped first, so a kept entry a revision carries over from the version it replaces
stays only when the revision is kept again. A row stored in the shadow that drops a kept
entry of a version it is written over there under its id, the version it is served or the
head it lands on, a deleted one too, retires that id's links to the turns a capture stored
beside it in the shadow (`labels.retire_narrowed_links`): those turns were read under the
kept label, and the row keeps the id, so its readers would open them as
[declassify](#declassify) describes. A keyed write stores the union of the served label,
which keeps its entries, but a write served the target's version that lands in the shadow
on a head of another version carries no entry of that head's: a writer under the target's
name that put a version back there (a rollback, a restore, a copy rule's copy) deleted the
shadow version and left its links. So a row that carries the served version's id and lands
on a deleted head, on a live head whose links it reads wider (`labels.links_wider`, items
included, the write's own taken from its label), or on a head of another id, retires them
too. A link names a key and an id, not an identity, and a restore that rebinds its agent or
files a row under its person writes the id at another identity, so memory.set's row that
lands on no head at its identity is judged by the heads of the id under its key at the
other identities, and keeps the links only beside a live one it reads them no wider than
(`labels.landings_wider`), as a restore's row is judged. No key is held on those heads. A
revision by id lands over the version it was built from, its head. It retires them right
before the row (memory.set's `_store_label_state`, a revision by id's `_land_revision`),
where a retirement that fails, or a read of the heads or their items that fails, refuses
the write with nothing stored, and again once the row's insert or commit is sent, whether
it was answered or its answer was lost and whatever the steps after it did, by the
judgement the first one made, with nothing read again (`write._after_stored`,
`_land_revision`), for a capture's link written between the two. The row may stand by then,
so a failure of that second retirement is recorded for the projection repair
(`memory_belief_sources_retire`, `labels.retire_landed_rows`), never answered, and so is a
write whose row was sent and not confirmed in, which may land after the retirement that
followed it; a refusal that wrote nothing leaves nothing to retire again, as does a
Postgres commit that raised with its answer not lost (`high_fence.may_have_landed`). The
failure carries its writer's clock as its bound (`through`). The repair waits until its own
clock is past `through` plus `projection_failures.LINKS_RETIRE_MARGIN_S`, which allows a
capture's stamp from another replica's clock to run ahead of the writer's and a row not
confirmed in to land, then retires the links the row holds that were written by then; a
failure with no bound is given up with nothing retired. So a later capture's link of a
version that stands loses its evidence in two windows: written between the write's insert
and its second retirement, which retires every link of the row to a turn stored beside it,
or within that margin of `through`. A link written after both keeps its evidence. A deleted
head keeps its label columns (`build_memory_version_row`), so a write served a version
under the other name that lands on a kept version deleted under the same id is judged by
that version's kept entry. Retired over that head alone, or judged by heads at other
identities, versions the request may not be served, the retirement and the reads it is
judged by run as private work under the op's name (`op_named`): the request's counted work
and ledger row do not tell the version is there, and `system.query_log` still groups its
statements under the op. A kept row is its person's, as every row whose label carries a
person's entry is: a write that names another `user_id` is refused 422 `person_entry_user`
([person entries](#person-entries)).

A `derived_from` item carries per-item entries too: a mirrored copy it cites carries the
copy as an item, and a row it cites carries the items its label set holds, so the write is
settled over what the cited row was drawn from. The mirror of a cited copy never joins the
label, while a mirror its `labels` declare, or one its `derived_from` names with no item of
it, is refused 422 `derived_from_mirror`. An op that stores no content carries no item, so
it refuses a `derived_from` that cites one, 422 `derived_from_mirror`.

A revision keeps the items of the version it replaces (`labels.with_revised_items`): a
keyed write adds the served version's items to its own and is settled again over both, and
a write the server makes keeps that version's label and items as they are. A keyed memory
write reads the version it revises under the `user_id` it is made for, which its own reads
settle first. A write they keep is its person's, so it reads the key under the person's
`user_id`: a version stored under `-` is not the one it revises, and stays live for that
version's readers beside the new kept row. A write its own reads do not keep reads the key
under the `user_id` it names, and when the settle over the served version keeps it over a
version of another user, such as one stored under `-` for its whole target, it is filed
under the person's `user_id` beside that version, which stays as it was ([kept versions
and sharing](#kept-versions-and-sharing)). It reads the key again there and is settled
again over the version it is served, which it replaces, so a person's earlier kept
version passes its items on, as it does to a write that names the person's `user_id`. A
document is one row at its address
whatever its `user_id`, so a document revision kept for its person is that person's
document, and its `kept_in` names that person. Under the Postgres memory authority a
working-memory write whose own per-item reads settled its label stores its item set and
removal entries outside the transaction that locks the block's row, and that transaction
stores the label set with the row: `working_memory.set`, whose label is its own over any
head, stores them first and writes in one transaction. An append or replace whose label
depends on the head it keeps the text of (its own reads settled it, or the head's label
set carries items) leaves its first transaction once it finds the head, settles its label
over it, stores those, and writes in a second transaction; it is refused 503
`derivation_pending` when another write moved the head between the two. Any other write
is stored in one transaction.

Each stored row answers how it was stored (`PerItemRow`), a multi-row write on each of its
result rows (`written[]` of `memory.bulk_set` and `knowledge.bulk_add`, `results[]` of
`memory.import`), and a `knowledge.bulk_add` entry held as a draft, which has no
`written[]` row, on its `outcomes[]` row: a kept or withheld row `withheld` with its
`reason`, `message`, `kept_in` (`namespace`, `user_id`) and `ways_forward`; a labelled row
of a person `withheld_from_readers`, how many readers of the target the items' lists leave
out, counted only when every item's list admits the caller and omitted when none is; a
labelled row whose readers could not be counted, and every labelled row of a writer with
no person, `withheld` without `kept_in`, the same whether or not a reader is left out. A
row no item attributes answers neither. `withheld` names the items (as `derived_from`
names them, the first `write_label_max_items` of them, with `items_total` counting them
all) only for a caller every item's list admits, and its message names no item and no
count. The answer's `applied` says once, for the call, when
`kept` was asked by a writer with no person. A dry run (`memory.set` with `dry_run: true`)
answers the same outcome, stores no item set, label set or row, and runs its conflict
check under the per-item mode `none`, so its verdict and peers leave out every row whose
label carries items.

A capture from messages (`memory.set_from_messages`, marked `per_item_only`) takes no
label from its writer's reads, as the [derivation census](#derivation-census) lists it,
but its item reads settle each fact it extracts as above, each answered on its `written[]`
row and the call's `applied`. They are those of the request's run, of the MCP session's
run and writer identity key, and of a bot's token run (`labels._item_reads`). It reads no
`derived_from_run`, so a client names the run its turns draw on as `X-Loom-Run-Id`, as the
coding plugins' memory windows do: a read under the writer identity key alone attributes
it only within `labels_token_run_window_s`. The handler computes the label its facts take
once, before the queue, the model call and any row (`labels.attribution_of`, inside one
`labels.one_call` that the facts' labels share), and refuses there, with nothing stored,
where every fact's write would: 503 `derivation_pending` for reads not yet all recorded,
503 `rollout_incomplete` for an item entry before every live build stores rows that carry
items, 422 `label_too_wide` (cause `reads`) for more reads than one read holds, 422
`per_item_label_over_limit` past `kept_label_max_items`, and 422 `person_entry_user` for
facts kept for a person whom the request's `user_id` does not name (`labels.person_user`).
A capture held for its writer's review (`proposed`) that they attribute is refused there
too, 403 `review_required`, as `memory.set` refuses a proposal stored apart. So is one
whose facts the target's review rule would hold for its writer, stored under no user and
no session (a fact kept under its person is outside the rule), as `memory.set` refuses a
write stored apart that the rule would hold (`extract.handler._refuse_held_apart`). The
whole capture is refused before the model call, so a restatement of the fact a key holds,
which `memory.set` lets through under the rule, is refused with the rest. A call they
attribute is extracted in the request whatever `defer` and `extraction_defer_agents` say,
since the queue's replay holds no token to attribute its facts to.

Every fact of such a call carries the same items, so every one is stored apart or
refused: each goes through the per-item step of a bulk write
(`bulk_labels.write_extracted`, [each entry of a bulk write](#each-entry-of-a-bulk-write))
and is written alone, a single `memory.set` with its own embedding, conflict check and
inserts, four keys at once. It keeps the extraction's own marks, so its text is vouched
for by nobody, and none adopts a stored memory. As for any entry written alone, it
stores no `concepts`, `topics`, `derived`, `question_topic`, `temporal_anchor` or
`temporal_confidence`, runs no value-update detection, and states no entity types or
ontology notes; its `next` names each such field the fact set off its default, and
`detect_updates` when value-update detection is on. The projections that key a fact by the
call's identity, or serve it to every reader, leave it out: it is linked to its evidence
by the memory id its result names, under the derived shadow it is stored in, where a user
erasure (`user_key_pairs`), its census and search's evidence count key its links, and it
is no source of the session digest and, for a typed record, no `memory_records` row. A
failed link is recorded for the projection repair under that shadow and under the user the
fact is stored under, naming its memory id, the version the call stored and that version's
`label_set_id` and `reach_removed`, and the turns the call links the row to, each with its
support type and span, so the retry links that row alone, to those turns, and the user's
erasure finds the record (`extract.evidence._link_apart`). A failure that names no turns
for a row has the retry link it to every turn the failure names, under `extracted_from`
with no span. The retry reads the row's head from the authority
(`heads_by_ids_for_write`: Postgres's under its authority, else
ClickHouse with sequential consistency and the decision settings) and links the row only
while the head stands for that version (`labels.stands_for`,
`projection_failures._retry_apart_links`): the version itself, or another under the same
`label_set_id` and `reach_removed`, which admit the same readers. The turns were stored
under that label, and a later version under another, such as a declassification's, may
admit readers it did not. A failure that names a version without its label columns is
linked at that version alone. A row that no longer stands, or has left the shadow
(deleted, moved to the target, superseded), has the failure's links retired, in case the
call or an earlier attempt wrote them, under the key the failure recorded for it, and
links nothing; with no row left standing the failure is given up (`version_changed`), and
so is a failure that names no version (`version_unrecorded`). A read that finds the row
behind its version, or ids not aligned with the failure's keys, leaves the failure open.
Under the Postgres authority the retry links a standing row only once ClickHouse's head of
its key is at the authority's version (`reads.clickhouse_head_versions`), and leaves the
failure open while one is behind, as the retry of a capture's own rows waits for a row
ClickHouse does not show yet: `memory.evidence`, the deep pass and source passages judge
the links by ClickHouse's copy, and its older version, under the same id, may admit readers
the stored version does not. A row whose delivery is parked keeps the failure open until an
operator retries the delivery, a later write of its key is published or the row is deleted.
The call itself holds back the same way. Under the Postgres authority its write can answer
at its commit, before ClickHouse holds the rows it stored apart, so before it links them it
reads ClickHouse's head of each row's key (`projection_failures.behind_clickhouse`). A key
ClickHouse holds no row for counts as behind, since a kept version can share its id with a
version at another identity. The call reads again for the rows still behind after
`pg_memory.DUE_AFTER_S` (50 ms), when a write alone's delivery comes due, and after each of
the next two lane passes, as the lanes pace them: `LOOM_PG_PUBLISH_INTERVAL_MS` apart
(100 ms by default), never closer than `pg_lanes.MIN_PAUSE_S` (50 ms)
(`extract.evidence._behind_once_due`). That is at most four reads whatever the setting,
over 50 ms and two passes of sleep: 250 ms by default, 4.05 s at the setting's largest
value, 2000. With `LOOM_PG_DELIVERY_ENABLED` off no lane publishes the rows, and the call
does not wait. It links the rows ClickHouse holds by then and records the rest for the
retry as a failed link is. Those reads and links run as private work, since which rows
ClickHouse holds can turn on versions the capture may not be served.

A row recorded that way serves none of its turns through `memory.evidence`, the deep pass
or source passages until the retry links it. The `projection_repair` worker runs a pass
every `LOOM_PROJECTION_REPAIR_INTERVAL_SECONDS` (300 by default), and each process retries
at most `LOOM_PROJECTION_REPAIR_MAX_FAILURES_PER_PASS` (25) failures a pass, one at a time,
shared with every other projection, so the row waits for the next pass, or longer when more
failures are due. With `LOOM_PROJECTION_REPAIR_ENABLED` off, only an operator's retry
(`ops.projection_failures.retry`) links it.

Once its links are in, the call and the retry each read the row again the same way and
retire their own links of a row whose head no longer stands for the version the call
stored (`evidence.unlink_moved`): another write of the key under the same label set and
removals, a `memory.pin` or the entity extractor's version, keeps them, and one under
another label retires them. A link names a key and an id, not an identity, so they read
every head of the row's id under its key, at every identity, deleted ones too, and retire
the links too when another of those heads reads them wider than the head that stands
(`labels.links_wider`), a head a restore that rebinds its agent or files a row under its
person writes, or a deleted one a rollback or a restore can put back. The reads, the
judgement and the retirement depend on versions the capture may not be served, so they run
as private work under the op's name. A write that stores the row under a label admitting
more readers retires its links before its insert and again after it, and every link insert
is waited, so of a link and a write that race, the one that lands second sees the other:
the writer's second retirement finds a link the capture's recheck read too early to judge,
and the recheck finds a version the writer's retirements came too early to see. The
rechecks read with sequential consistency whatever `LOOM_CH_READ_YOUR_WRITES` says. A
recheck that fails leaves no link known to stand, so the call retires its own links of
those rows up to the first retirement that fails, then records them for the repair as a
failed link is (`extract.evidence._retire_own`), as private work, since whether the
recheck failed can turn on heads the capture may not be served. Which of a memory's links
name a turn stored in the shadow is read by the turns' ids alone, since a link carries
neither the user nor the session its turn is stored under, through the `evidence_id_bloom`
skip index of `loom.memory_evidence`.

What the call stores from its turns takes its facts' outcome (`extract.handler._turns`).
It stores them apart only once every live process runs migration 507
(`label_scope.CAPTURE_TURNS_MIGRATION`, `instances.fleet_at_cached`), whose session and
person erasures reach them there; until then it stores none of them and names
`memory_evidence: projection_skipped` in `degraded`, since an older build's erasure would
leave them behind and pass its census. Before any turn is stored, the call stores the
facts' label set (`labels.record_write`; a 503 there is `retryable`). Once a fact is
stored apart, it stores the turns' evidence rows in the target's derived shadow, so the
evidence ids it hands the facts' links name rows beside them, under the call's user
(`labels.attribution_of`: the person's for a call label kept for a person, else the
request's), which a fact whose own label settles otherwise, such as one that revises its
person's kept row, is not stored under; a call that stores no fact apart stores none of
its turns, since no link would reach them, and names `memory_evidence: projection_skipped`
in `degraded` with the reason `no fact stored apart` (`extract.handler._EvidenceWrite`).
`loom.memory_evidence` has no label column: `memory.evidence` reads the turns of a row's
links under the namespace the row is stored in and its target. Under the Postgres authority
it takes the row from the authority's heads, for a read under a concrete agent and a `*`
user or session too (`evidence_reads._key_head`, `pg_memory.heads_for_identity`): ClickHouse
may not hold a revision committed there yet, and would serve a reader whom the revision's
label leaves out the older version and the turns its id links. That open-axis read takes the
head on `loom.memory`'s rules on either authority, with no version an open publication
request lets in. The source memories a derived row's links cite are read by id under the
namespace and its shadow, on `loom.memory`'s rules with no requested version either, the
newer head of an id held under both names served, and under the Postgres authority from the
authority's heads (`pg_memory.source_heads_by_ids`), whose deletion or `high` mark
ClickHouse may not hold yet. A source the caller's label scope leaves out answers as one
with no row, in the same statement. Search's source passages and `memory.ask`'s deep pass
read a hit's memory under the name it is stored in, under the caller's label condition, and
its links under that name and, for a shadow, the target, whose links they follow by the
memory's id alone: a fact revised under a label keeps its id in the shadow and the links and
turns of its earlier versions in the target. A link joins a turn stored under its own name
and, for a link of the shadow, under the target: a capture no per-item read attributes that
restates a key whose live version is labelled stores the fact and its link in the shadow and
its turns in the target. A link of the target joins only a turn of the target
(`payload._source_passages`,
`deep_evidence.fetch_raw_evidence`), so a turn stored apart is served only through a fact
its reader is served, never through a fact of the namespace that links it. Each of these
reads judges such a turn by the label of the fact's version whose link it follows, so a
write that stores the fact under a label admitting more readers retires its links to the
turns stored beside it ([declassify](#declassify), [outcomes](#outcomes)). The deep pass,
the source passages and `memory.evidence` judge a link by the latest row of its key and
turn, the one a merge keeps, or by its tombstone where a live row and a tombstone share
the whole second of `created_at`, before they keep the links of the memories they read: a
turn two memories of one key link in different seconds opens for the memory of the later
row alone, whether or not the caller is served that row, and a link written again in a
later second than its tombstone opens, merged or not. A link written again in its
tombstone's second stays closed until a merge keeps the row written last. Two live rows of
one second tie, and until a merge keeps the one written last the turn opens for the memory
of the row the read meets first (`named_memories.latest_links_sql`, read by
`deep_evidence._links_sql`, `payload._source_links_sql` and
`evidence_reads._belief_links`). The retirement lands before the write stores the fact, so
these three read the links with sequential consistency and the decision settings, whatever
`LOOM_CH_READ_YOUR_WRITES` says, and judge them in that same statement by the fact's
newest version (ClickHouse's copy under the Postgres authority) under the caller's label
condition: `memory.evidence` by the identity and key of the row it serves, whose head it
reads in a statement of its own, and the deep pass and source passages by the rows their
hits name (`named_memories.memories_sql`). A replica that trails the retirement would
otherwise serve a retired link beside a version that admits more readers, and a head read
that trails a revision under a label admitting fewer readers, such as a capture's that
read another namespace (`labels.stored_label`), would serve that revision's links. A
reader admitted to a version only by an open publication request is served none of its
turns (`named_memories.fill_terms` leaves requested versions out). The evidence support
count that `memory.search` weighs in its confidence (`evidence_support` in
`calibration_explanation`) reads the same memories and links, in one statement: the live
links of the memories the hits name, each counted once, and none of another row of a hit's
key, such as another writer's row, another person's kept version, a labelled row under a
set the caller does not read or a row that carries a removal the caller does not hold
(`evidence_support._evidence_support_count`). A shared hit names the row its copy's first
`promoted_from` entry names in the copy's namespace and counts the memory of that row's
newest version, read under the same condition and the search's own filters, as a cited
memory is, while that version in the namespace is live: nothing once a delete or a
revision under a label leaves a tombstone there, a restored memory's own links, and after
the key is set again the new memory's alone (`named_memories.copy_source_term`). A link is
judged by the latest row of its key and turn, the one a merge keeps, or by its tombstone
where a live row and a tombstone share the whole second of `created_at`: a turn two
memories of one key link counts for the memory of that row alone, and a link written again
in a later second than its tombstone counts, merged or not. It reads no turn, so where a
capture stored a link's turn changes no count. This count and `memory.backlinks`'s
`evidence_count` (`evidence_support.key_support_count`) read the links with sequential
consistency and the decision settings too, whatever `LOOM_CH_READ_YOUR_WRITES` says, when
they read links under a derived shadow's name: on a replica that trails a retirement,
either would count a retired link beside a version that admits more readers. A retirement
tombstones links under a shadow's name alone, so a count that reads targets alone, such as
one of a caller that reads no set of the shadow, reads plainly and costs no sync
(`evidence_support._counted_reads`). The rows and bytes all three read grow with
those other rows and their links, so each holds the request's store figures back by the
scope it reads under ([reading labelled rows](#reading-labelled-rows)); hits that name no
memory send no statement. For a page whose hits all name their memories by key, the
search's count reads those keys' live links first, and no version when none is live. Every
other read that serves a session's turns reads the target alone, the session read that
tells whether a session holds evidence turns among them
(`session_lexical.session_source`), so such a turn never shows. Who may delete a session
counts such a turn only for its writer and an admin of the namespace (`session_writers`,
`session_reach.delete_verdict`): another reader's turn neither refuses a delete nor
confirms the session, a session of the caller's turns there alone stays theirs to delete,
and the session's erasure deletes them. The raw-turn chunks are stored in the shadow
beside the evidence rows, under the same user, carrying the label
(`label_scope.DEPENDENT_COLUMNS`), so the chunk leg serves them under the label scope, and
name the first fact stored apart as their parent, so the redaction of that fact purges
them (`redaction.key_derivative_scrubs`). A chunk is keyed by its session, its place in
the call and its text's hash, so captures that chunk the same text in one session store
rows of one key, and a merge keeps the last written: a reader whom the earlier capture's
label admits and the later one's does not then finds no chunk of that text, while the
earlier capture's evidence rows stay. Their links to the turns they copy
(`loom.memory_chunk_sources`), through which a person erasure finds them, are committed
before them, and a failed link write stores no chunk
(`chunk_projection.write_memory_chunks`). A failed write of either is recorded as
`memory_chunks_apart` under the shadow and that user, its payload holding the label
columns and the call's evidence ids: the shadow holds every attributed capture's turns of
the session, each under its own label, so the retry chunks and links the call's turns
alone, and a failure that names no id stays active. None is recorded as
`memory_chunk_sources`, whose repair links chunks that are already stored: until it ran, a
person erasure would not find them. The user corrections the turns hold and the assistant
rules filed from them as learning candidates are not stored: neither table carries a
label, the namespace's admins read every author's correction events and review the
candidates, and an accepted offer or a promoted rule is stored for every reader. The call
names `user_corrections: projection_skipped` and `learning_candidates: projection_skipped`
in `degraded` (`user_corrections.should_ask`, `assistant_learnings.file_assistant_rules`).
A user erasure reaches the evidence rows and chunks by their user, a namespace erasure
through the shadow its scope names, and a session erasure counts and deletes the session's
evidence rows in the target's shadow beside the target's (`scopes.SESSION_SHADOW_TABLES`)
and, before them, the raw-turn chunks a capture stored in the shadow
(`scopes.SESSION_SHADOW_ONLY_TABLES`, by their `memory.set_from_messages` source, so a
long value's chunks stay): a person erasure finds a chunk's user only through its turn's
evidence row, so no chunk outlives the rows it copies. A person erasure that erases a fact
stored apart deletes the turns its links name and the chunks that copy them under the user
of each turn's evidence row, whichever fact a chunk names as its parent and whichever user
the fact is stored under, so another person's capture of the same text in the session
keeps its chunk; the chunks of a turn whose evidence row is gone, as once the purge
deleted it, are bound to the fact's user. Its residue census counts what is left of them
(`derived_erasure.purge_turns`, [speaker erasure](speaker-erasure.md#derived-rows)). A
turn goes whether or not it quotes the person, since the fact was judged on what it took
from the turns, and with every fact of the capture that links it: the extractor often
links each fact to the whole window, so a fact of the capture the erasure keeps loses
those turns and keeps its links, and `memory.evidence` serves it with no turn text.

With auth on, a capture no item read attributes reads its keys' live versions
(`labels.key_pairs`, one read). When one of them holds a version in the derived shadow, or
one hidden from its writer, the capture goes through the same per-item step: that fact is
written alone over the version, as `memory.bulk_set` writes such an entry, so the key keeps
one current version, and the other facts go to the batch path. A queued capture's replay
binds no token, so it is served no shadow version and its facts carry no label: such a
fact is written alone into the target, compared against no hidden version, and its write
supersedes the shadow version as every keyed write does ([one current version per
key](#one-current-version-per-key)). A capture held for review (`proposed`) reads no key
and takes the batch path whole, since its facts wait beside their keys' versions and
supersede none, and so does every capture with auth off, when no read is served a shadow.
The handler reads the namespace's review rule and the session's queued windows for an
attributed call before anything is stored, so a 503 from either read is `retryable`, as
the item reads' are.

`memory.append_batch`, also marked `per_item_only`, gives its whole batch one outcome:
its keys are new and its item reads are the request's, so its handler settles the label
once, before any check (`labels.attribution_of`, inside one `labels.one_call`), and
refuses there with nothing stored, as a capture does: 503 `derivation_pending` and
`rollout_incomplete`, and 422 `label_too_wide` (`reads`), `per_item_label_over_limit`
and `person_entry_user`. A batch they attribute is stored whole, in one commit, in the
target's derived shadow: every row carries the settled label set and its items, under the
person's login handle when the batch is kept for them and under the request's user
otherwise, and the label set and item set are stored right before the commit
(`bulk_set._append_apart`). Each written row answers its label as a `memory.bulk_set`
row does (`labels.row_fields`: `label_checked`, `input_namespaces`, and `withheld` or
`withheld_from_readers`), and the call answers `applied` once. Its keys must be fresh
under both names: the handler reads each key under the target and its shadow, and the
commit holds each to having no head under either, so a version under either name refuses
the whole batch. The batch links no evidence and states no graph fact, and a webhook hears
of no row in the shadow; erasure and its census reach the rows under the shadow, as any
row stored apart.

A settled write names its item set by the id that set is stored under: the first
generation no whole purge retired (`labels.item_set_for`; a dry run, which reads nothing
more, names the first). The set is stored once the write is settled over the version it
revises, before its label set and row (`labels.record_write`, `labels.record_items`), so a
write refused at that settle stores nothing; a dry run stores none. A copy and a source's
upload, which store no content of their own, refuse a label that names a mirror, 422
`derived_from_mirror`. Each write is counted once by outcome and writer kind as its item
set is stored, before the checks that follow it (a precondition, a quota, a conflict), so
a write they refuse is counted too, and each refusal past `kept_label_max_items` as it is
refused, unless the write is a dry run (`loom.write.derived_from_mirror`). A `memory.move`
with no `value`, `tags` or `entities` override over a version with items is counted
neither way: it stores the outcome of the row it renames, which no read of the move
settled (`labels.record_carried`). One with an override is counted as the write its reads
settled, and so is a revision whose joined label it stores in place
([revisions](#revisions)).

## Tasks and the run board

A task outcome and a run's texts are not memory rows, and the task plane does not read
through the label condition, so a write that stores one keeps its outcome on the row
itself: the ops that store a line (`stores_lines`: `task.complete`, `task.fail`,
`task.wont_do`, `task.progress`, `run.progress`, `run.complete` and `run.intent`) take
`per_item_outcome` and answer `withheld`, `withheld_from_readers` and `applied` as an op
that stores content does. `labels.line_label` settles the write over the item reads that
attribute it, as a memory write is settled, and the line is stored as two columns:
`item_set_id`, the line's item set (0 for none), and `kept_person`, the one identity that
reads its text: the person for a kept line, the writer identity for a withheld one, '' for
a labelled one.

A task's line covers its reason and outcome: `task.complete` and `task.fail` replace both
and store their own line, and `task.wont_do`, which replaces the reason and keeps the
outcome, joins the stored outcome's line. A task event carries the line of the note,
reason and patch it records (`task.progress` sets the event's line and leaves the row's,
and a `task.complete` that sends a note and no outcome sets the event's line and stores
none on the row, whose texts it leaves empty). A run board row's line covers `doing` and
`last_action`: a report that leaves one of them in place joins that text's line, and a
report that writes neither keeps the row's; a begin carries the stored line with the texts
it keeps. A run row's line covers its `final_response` and `summary` (`run.complete`,
which joins the line of a text it leaves in place; a begin keeps it with the summary; a
`session.brief_save` that adds its done items and dead ends to the summary joins the row's
line, as a close that leaves both texts in place would, and one whose line cannot be
settled leaves the summary as it was), and a run intent's line its declared `summary`,
which overlaps serve to other runs' callers. A run check's line covers its `command` and
`summary`: a check replaces its id's row whole, so it carries the write's own line, which
`run.progress` and `run.complete` settle once for the write's checks, and a check with
neither text carries none. A commit carries no line: its subject is the one the run's
repository holds for its own readers, masked as the run's other texts are, and a subject a
client sends there is not held to this rule.

A write that drew on no item keeps the stored line, and its answer says how the line
stores the text: `withheld` with the labelled message for a labelled line, with `kept_in`
for a line kept for the writer, and with a message that names no holder for a line kept
for another identity, which alone reads the text the write joined. A joined line carries
both item sets and is settled again over them as a memory write that revises a row
carrying the stored line's items is (`labels.with_revised_items`), for the writer's
person: a kept side stays kept for its holder unless the holder asks for `labelled`, and a
write never joins text its writer does not read (409 `PRECONDITION_FAILED`,
`reason: "kept_for_another"`): a line kept for another holder, or a labelled line with an
item whose list does not admit the writer, which a join kept for the writer would let it
read. On `task.wont_do`, which keeps the outcome, only the author who kept it, or a writer
that read no restricted item, can write the reason. A join past `write_label_max_items` is
kept for its writer or withheld, and a join whose items leave out a reader of the
namespace is kept for the writer's person, though each line alone would be labelled; the
answer says how the joined line was stored. A line keeps no count of its items, so a set
is whole while its items still give its id at the generation it was stored under
(`labels.whole_item_sets`): a set that an erasure of a mirror emptied or cut short, or
that holds the retired row a whole purge adds, lost items, and no set holds them beside
the write's, so the write is refused 409 `reason: "items_gone"`; a stored set that cannot
be read refuses it 503. A question's line is written by `question.ask` and
`question.answer` alone (below): a task write that would store one on a question is
refused 422, and a reassign posts its replacement with no line.

The other task texts are stored with no line of their own: the title and brief of
`task.create` and `task.update`, the constraints of `task.accept`, the notes of
`task.accept`, `task.unblock`, `task.resume` and `task.update`, and the reasons of
`task.cancel`, `task.defer`, `task.block`, `task.reopen` and `task.reassign`. Those ops
take no `per_item_outcome`, and their events carry no line; a reason one of them stores on
a row that has a line is read under the row's line.

A `run.complete` that sends a reflection stores it as a memory row, labelled as a
`memory.set` over the same reads is, with the close's `per_item_outcome`. It cites the run
it reflects on (`derived_from_run`) when the run's record is the writer's own and the
run's reads label the writer's writes: a bot's, or a person's into a namespace that labels
people's writes (`label_person_writes`). A lesson drawn from restricted items is then kept
or labelled, and a bot's run that read nothing declares no Loom source rather than refuse
the lesson. A lesson whose label is refused is not written, while the close stands.

The brief a `session.brief_save` stores carries no line and no label: the op is not one
that stores content (`stores_content`), so it settles no outcome for the brief row and
takes no `per_item_outcome`, and `session.brief_get` and `session.brief_list` serve a
brief with no item check to every reader of its key, which for a token not narrowed to a
user is every brief of its namespace. The done items and dead ends a save adds to a run's
summary are stored kept or labelled on the run row, and the same text stays readable in
the brief: the summary fill does not cover the brief.

- kept or withheld: the line's text is served to its holder alone; every other reader sees
  the row's state, times and owner, and `kept private by its author` in place of each text
  field that holds text (`label_scope.KEPT_PRIVATE_TEXT`), and the row is counted.
- labelled: a request whose check refuses an item of the line
  (`namespace_labels.items_admitted`, over the whole item sets `labels.whole_item_sets`
  reads) is not served the task or event and does not count it; a run's texts read as ''
  on `run.get`, `run.list`, `run.active`, a linked run and an overlap, and a check's
  command and summary on `run.get`. A set that lost an item, and one whose items cannot be
  read, refuses.

The reads take the rule in `server/tasks/app/per_item.py`, which passes the store the sets
to leave out (`rows.per_item_candidates`): a list or a pull reads its candidates with
`item_set_id` and `kept_person`, checks the distinct sets of the labelled lines, and reads
again with the refused sets left out until a read holds none, so a page is never short;
past three reads or `LINE_SETS_MAX` (1,000) sets it leaves out every labelled line. A pull
under the Postgres memory authority claims in one statement, so it checks the inbox's
labelled todo lines first and claims only the labelled lines whose sets the check
admitted: a line that reaches todo after the check (a reopen, the resume sweep) is left
out, not claimed unchecked. `task.counts` keeps its statement and subtracts, per group,
the labelled lines the caller's check refuses, read after the count by one statement of
at most `LINE_SETS_MAX` + 1 (group, item set) pairs; past the bound a second statement,
which reads every group as the count does, subtracts every labelled line of each group. A
labelled line stored between the two reads lowers the count rather than show in it, but
one whose status moved between them is counted, for that one answer, in the group it
left. `task.updates`, `task.watch` and `task.history` drop the events whose labelled line
the reader's check refuses. The cursor reads of `task.updates` and `task.watch` span many
tasks, so they also drop every event of a task whose row's labelled line the check
refuses, a task the reads answer as missing, whatever line the event carries: a page's
labelled task lines are read by the tasks' keys (`repo.task_line_sets`). A webhook notice,
whose receiver is checked against no list, drops every labelled event and every event of a
task whose line is labelled. The cursors of `task.updates`, `task.watch` and the webhook
delivery move past the events they dropped (`rows.EventPage`), so a long poll or a
delivery pass never reads them again, and a `task.watch` stream sends an `id` frame with
no data past them, so a reconnect's `Last-Event-ID` resumes there. A cursor read whose
item sets cannot be read fails instead (`task.updates` answers 503
`label_state_unavailable`, and a `task.watch` stream ends), since the events it would drop
for that reason could be served a moment later: `next_seq` and the stream's last `id` stay
where they were. One cursor read takes at most `repo.EVENT_PAGES_MAX` (5) pages past such
events: a long poll or a stream whose read moved past only such events reads on at once
rather than wait for a wake, and the next delivery pass goes on from where the last
stopped. Each read of a long poll (`task.updates`, `task.pull`) or a stream checks the
items' lists anew (`namespace_labels.renew_items_memo`), so a reader taken off a list is
not served the line's events on what an earlier read of the request found. A create retry
answers the poster its own task whose labelled line its check refuses with its reason and
outcome blank. The session judge reads no final response whose run carries a line with
items. Each statement that reads `loom.tasks` or `loom.task_events` takes the filter or
has an exemption with its reason (`tests/unit/test_task_per_item_reads.py`).

A request served the text of a line that carries items, a labelled line its check admits
or a kept line it holds, notes the line's item set (`request_work.note_served_item_set`),
and the run's record stores its items as item reads, as it stores a served memory row's
(`run_reads.record_reply`): a later write of the reader that copies the text is labelled
or kept by those items. A line read as the placeholder or as '' notes nothing, nor does a
text the reply leaves out: one a `run.list` call's `fields` do not name, a summary of an
overlap `run.intent` shows as presence or hidden or past its cut, a linked run's summary
when the call asks for none. The `task.watch` stream is no registered operation and
records no read of any kind, so it frames an event whose line carries items, a labelled
line the reader's check admits or a kept line the reader holds, with the line's reason,
note and patch empty (`per_item.events_streamed`): the event still wakes the reader, and
`task.updates` serves the texts and records them.

A user erasure takes the rows each table's user predicate names
(`server/erasure/store/census.py`), and a namespace erasure the rest of the namespace's
task and run board text. A line kept for the user is text only they read, so it goes with
them, as a memory kept for them does: the step that owns each line table in the user scope
(`tasks.person_delete`, `tasks.delete`, `agent_runs.delete`, `run_ledger.delete`, and
`pg_tasks.delete` under the Postgres memory authority) blanks the texts of each line whose
holder is one of the user's spellings and clears the line (`predicates.KEPT_LINE`,
`steps_ledgers.scrub_kept_lines`). The row stays, with its state and every other text, so
a task another principal posted keeps its title, brief and history, and every reader then
reads the line's fields empty. The user census of each line table counts those lines
stored up to the second the erasure was recorded in (a task's by its last update, an
event's by its time, a run's by its close or, while it is open, its start), since a
person who keeps working stores new ones behind the step; under the Postgres memory
authority `pg:loom.tasks` also counts the events kept for the user that the outbox has
not sent, for which `pg_tasks.delete` waits the insert bound, so that `tasks.delete`
blanks them in `loom.task_events`. A line withheld for a bot's or a token's writer
identity names no person, and goes with its namespace.

### Questions

`question.ask` and `question.answer` store lines too (`stores_lines`), settled for the
readers of the namespace that owns the question's inbox. That namespace's readers are the
question's addressees: `to` names a question inbox, never a person, and every reader of
the inbox's owner namespace is served the question and every writer there may answer it,
whoever the run's person is. The ask is settled by the table above with those people as
the target's readers, so a person's question that its items would hide from one of them
is kept unless it asks for `labelled`, and a labelled one reaches those of them its items
admit.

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
  item records its decision as before. An answer that drew on no item of the answerer's
  keeps the question's line, and answers `withheld` for it as a task line write over a
  stored line does (`per_item.line_answer`): `kept_in` for a holder answering their own
  kept question. `question.answer` takes `dry_run`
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
  `LINE_SETS_MAX`), so each group stays one row. The run board's open questions are
  grouped by item set (`line_set`; a run holds at most six), and `per_item.counted_groups`
  drops the refused sets. The worklist lists through `per_item.listed`. The inbox counts
  subtract the hidden rows with the refused labelled lines, and a webhook notice drops
  every event that names readers.
- **Served text.** A question's title and brief are its line's text: a read that serves
  them (`task.get`, `task.list`, a run's questions) notes the row's item set
  (`per_item.task_text`, `per_item.note_read`), so the reader's later writes carry its
  items. An answer served whole notes the set it names (`answer_set`), or the row's, whose
  line it is held under (`per_item.question_outcome`), on every path that serves it: a
  task read, the asker's poll, a retry of the ask's key and a run's questions. The
  worklist names no question text, and notes nothing.
- **Retries.** Only the call that stores a question or an answer answers `withheld`,
  `withheld_from_readers` and `applied`; the stored row does not keep the outcome's
  reason, ways forward or items, so a retry of the ask's idempotency key and a poll answer
  the question as stored.
- **Erasure.** `readers` names a kept question's person, and a user erasure deletes every
  version of a question whose readers name the user, as it deletes one addressed to them
  or posted by their token (`predicates.QUESTION_PEOPLE` and its Postgres twin): a
  personal agent's question kept for its person goes with that person. Its events, whose
  `readers` name the person too, go with the user's own events
  (`predicates.TASK_EVENT_PEOPLE`). An answer kept for its answerer on another's
  question names them only in the answered version's `kept_for`
  (`predicates.QUESTION_KEPT_FOR`): the step blanks it in place, as it blanks a line kept
  for the user, and the outcome becomes `{"answered_privately": true}`, which every
  reader but the answerer read before. The question stays answered and served to its
  asker, and the census counts the answers it has not blanked yet.

## Decisions and user corrections

A decision a writer records and a user correction are stored in the namespace itself,
never in its derived shadow, with no item set or line, so neither carries an item.

`decision.record`, `decision.outcome` and a `decision.review` that writes the caller's
text (a correction, a note kept on its record, a reject's reason) refuse text per-item
reads attribute, 422 `derived_from_mirror`, and write nothing
(`labels.refuse_drawn_from_items`). A decision, its outcome and its corrected fields are
served to every reader of its namespace, `memory.for_file` and `decision.precedents` among
them, and `decision.pr_block` renders them into pull requests; a review record's note and
reason are served to the namespace's writers. A decision's record is kept only beside its
row in the namespace itself ([mined decisions](#mined-decisions)), where no item's list is
checked, so it can be neither kept nor labelled. The reads that attribute the text are
those that settle a line: the item entries of its run and of its token run
(`labels._write_evidence`). While they are not all recorded the call is held 503
`derivation_pending`, as a memory write is. As a line, it answers 503 `rollout_incomplete`
for a bot, or in a namespace that labels people's writes, after a mirror read made before
every live replica records item entries, and 422 `label_too_wide` (cause `reads`) for a
run record too large to read. Each refusal comes after the call's own checks: a decision
that is not there still answers 404, and a review the caller may not make answers that
refusal. A review that writes none of the caller's text (a confirm or
withdraw with no note, a decline, a repeat) is not refused. The refusal counts as a
refused write (`loom.write.derived_from_mirror`). Its message points at `memory.set`,
whose write is kept or labelled for those items, and at a run that read none once the
writer's reads have left `labels_token_run_window_s`; the dashboard says the same in its
own words. The decisions Loom records itself take their own paths: `question.answer`
records one only for an answer that carries no item, and keeps one that does on its
question's line, and a mined decision is labelled from its document.

A per-item decision, stored in its collection's access mirror and read only by the
people the list of its own item admits, takes its reviews' text by another check
(`labels.refuse_drawn_from_other_items`). The reads that attribute the text are the same.
An entry of the decision's own item is dropped, since every read of the decision checks
that item's list as it stands; the item is read from the decision's active record only
once the reads hold an entry. The text is stored in place when no entry is left. An
entry of any other item refuses it 422 `derived_from_mirror`, whatever that item's list
admits now: neither the decision nor its review records keep the item, so no later read
would check its list again, and no removal of it would find the text. The refusal says
the decision is served by its own item's list alone, and `items` names the first
`write_label_max_items` of the other items, with `items_total` counting them all, only to
a caller every one of their lists admits (`labels._caller_admitted`). Nothing is kept or
labelled: the decision has one row, read by one list. A correction's `dry_run`
runs this check and what the correction changes (`decision_review._dry_correct`: no
change, a key change, the people-field rollout gate) without the review lease, the
served-row note or any write; the blacklist and the version's other checks run on the
save alone. Neither text check counts a dry run's refusal.

A user correction (`loom.memory_user_corrections`, [user
corrections](../features/memory/user-corrections.md)) is recorded by the session capture,
which stores what it extracts with no computed label (`memory.set_from_messages` in the
[derivation census](#derivation-census)), and carries no item either. An offer is a
person's own correction of their own sessions: what to do instead, in their words, what
was wrong, restated from those sessions' turns, and the sessions it was given in.
`memory.user_corrections.list` serves it to its author alone, from sessions they took
part in, so `false` does not hold it back: it is served at every `include_per_item`
value. It stays served after its author leaves the list of an item those sessions read,
though what was wrong is restated from their turns and can carry the item's text. The
capture records no item it drew on, so neither an offer nor the rows the capture stores
for every reader of the namespace can be held to an item's current list. Of the two, the
offer reaches the fewest readers: two lines, shown to the author alone, who read those
sessions while the list admitted them, until they accept or decline it. A memory an
offer or an event names is named by key and hash alone. An event holds the same fields
and the turn's excerpt and is served to its author and the namespace's admins, as wide
as the capture it came from. A capture that per-item reads attribute records neither: it
stores its facts and turns apart, and an event would serve text drawn from its items to
the namespace's admins ([outcomes](#outcomes)).

## A conversation turn drawn from per-item reads

A conversation turn takes no entry for the namespaces its writer read: a thread is read by
every reader of its namespace, and a turn is what its writer said there. The ops that store
a turn (`stores_turns`: `conversation.append`, `conversation.import` and
`conversation.save_message`) take the per-item outcome of the item reads that attribute it
alone (`labels.turn_label`), settled as a task line is, and take `per_item_outcome` and
answer `withheld`, `withheld_from_readers` and `applied` as an op that stores content does.
A turn no item attributes is stored in the thread's namespace. A kept turn carries its
person's kept entry and is filed under their login handle (`labels.person_user`), so a user
erasure under that handle reaches it, and a request that names another user is refused 422
`person_entry_user`, as is a save that spells the handle any other way, since the
saved-message reads and the unsave find a saved turn by the user as sent; a withheld one
carries its writer identity's entry; either, and a labelled one, carries the items as an
item set and is stored in the thread's derived shadow with its label set, which its vector
row carries too. The label set and its items are stored right before the turn's row is
written (`labels.record_write`), once nothing refuses the turn. A request that served an
item itself and whose reads attribute its turn to nothing is refused 503
`derivation_pending`: the item's read is not recorded yet, and the turn would be stored for
every reader of the thread.

A turn is addressed by its msg_id under either name of its thread's namespace
(`conversations.message_home`): a re-sent append or import, a save and an unsave find it
wherever it is stored, and the thread's lock covers both names. A copy in the shadow counts
only where the request's label condition admits it, and a read of the turn by its msg_id
keeps to the label sets of the copies it admits (`TurnHome.label_sets`): a copy another
reader holds reads as absent, so the request stores its own turn under the msg_id and its
answer tells it nothing of the other. An admitted copy there that the request wrote, or
that is stored or saved for its user, comes before a copy of the namespace, so a turn
another writer stores in the namespace under the msg_id later does not take its place. A
key held by more copies than one read judges, none of them admitted, reads as held: the
request addresses none of them, writes no further copy and answers `deleted`. The msg_id is looked up before
the turn's label, so a re-sent turn writes nothing, records no label set and meets none of
a label's refusals. A save takes the label of every turn it stores: a turn found before the
thread's lock and gone under it is labelled then, and a turn found and then read as gone
answers `deleted`, so no turn is stored without the label its writer's reads give it. Each
copy keeps its own insert identity, saved owner and saved flags, and a save, an unsave or
an undo reads and changes only the copies the request admits; an undo reconciles the vector
rows of its own copies alone and passes none of them to another reader's copy. Two copies
under one msg_id in the shadow share that key's vector row, as two agents' turns under one
msg_id do in a namespace: while the first copy's row is live, the copy stored second writes
no vector (`StoredEmbedding.key_held`), sends its text to no embedder and answers as any
new turn does (an append `pending`, an import or a save `indexed`), so the answer shows
nothing of the first copy, and its reader finds it by the thread's reads and the lexical
search, never by the vector search. A row the first copy's undo or erasure retired, or a
failed embed's placeholder, holds the key for nobody: a re-sent import or a save embeds the
second copy, and so does the repair walk while that copy is ahead of the walk's cursor and
inside its window (`conversation_embed_repair_window_seconds`). The walk only moves forward
and passes over the copy while the first one's row is live, so an undo or erasure that
lands after the walk passed it leaves the copy to a re-sent import or a save. The row it
writes is stamped at or past every version under the key
(`StoredEmbedding.key_version_ts`), so it replaces the retired one. Under the Postgres
authority a turn's head is keyed without its label set, so the copies of a key in the
shadow share one. An undo leaves out a key that a live copy outside its batch holds, since
the head's tombstone would remove that copy too: the caller's copy stays live until its
session is deleted. A copy there reads the head's saver and saved state only when that
saver owns it (`turn_saves`): the state a request reads of its copy, a thread's reads, an
undo's reconcile and the saved owner a stored vector takes, and the saved, saved-by and
user predicates of the session search, the saved-message reads and a thread's turn check,
show no save of another reader's; a save of a copy stored for no user (`-`) shows only in
the saver's own reads of that copy's saved state. A save of a copy under a key whose head
another reader saved is refused `owner_mismatch`, which tells its reader that a saved turn
is stored under the key, and a copy stored under a key whose head an earlier undo
tombstoned reads as removed from its write on. A session's reach covers its
namespace's shadow (`session_reach.reach_sql`), and the reads of a thread and the
conversation search take the label condition on each row, so a shared conversation serves a
kept turn to its person alone and a labelled one to the readers every item admits. A
session's numbering numbers the turns of both names together under the thread's namespace,
and a shadow turn the condition hides is not numbered, so the thread counts nothing of it
for any other reader: a turn's ref is the reader's, and two readers of
a thread with a kept turn number the turns after it apart. A search hit and a ref read name
the thread's namespace, never the shadow. No derivation reads a shadow turn
(`labels.derivable`), so no title, summary or extraction holds its text, and compaction
leaves it live and verbatim. The embedding repair walk reads a shadow turn with its
namespace's recording state and as the copy it walked, by its label set, so a vector its
append did not store is repaired from that copy's own text. In the shadow it counts only
live vector rows under a turn's key, in a namespace a retired row too, which a turn a
compaction removed keeps, and it passes over a turn whose rows carry a removal stamp.

The reads of threads and sessions take the rows under the names of the request's label
scope, the shadow's among them when the scope reads one, and apply the condition to the
rows those names prune to, so the rows and bytes they read grow with a turn the caller is
not served. Each decides the request's store figures by its scope before its statement,
whatever it finds (`request_work.decided_scope`, `decided_terms`):

- in `conversations`, a thread's turns and their count (`list_thread`,
  `count_thread_msgs`), the recent threads, the saved messages and their ids, the live
  threads, turns and messages, and the titles of a namespace's threads;
- in `session_lexical`, a search's scope (`load_label`), the sessions it finds recorded, a
  session's turn numbers, holder and window, and the titles of its hits;
- the meaning leg's nearest turns (`conversation_search.vector_search`).

A scope whose condition reads a label column holds the figures back. Under the plain filter
they are held back in an org that may hold a labelled row: once a table's parts merge, a
granule at the edge of a namespace's rows can hold rows of the shadow sorted beside it. The
read of a thread's row (`conversations.fetch_thread`) and the lookup of a turn's copies by
its msg_id (`message_home`) take every row at their key whatever the caller is served, and
hold the figures back in such an org too (`request_work.withhold_store_parts_in`). There,
`conversation.get`, `conversation.list`, `conversation.threads`, `conversation.search` and
the saved-message reads carry no `ch` or `pg` part in `Server-Timing`, and their ledger rows
no statement figures, whether or not they find a turn; so do the writes that look a turn up
by its msg_id. In an org that holds no labelled row they keep their figures.

A session delete, its census and its Postgres heads cover both names
(`scopes.SESSION_SHADOW_TABLES`); a namespace erasure reaches the shadow with its target,
and a user erasure reaches the turn by its user. Who may delete a session counts, of the
shadow's turns, the writers of those the caller reads (`session_lexical.session_writers`):
a turn another reader holds there neither refuses a caller who wrote every other turn nor
clears the session's `deletable`, so the answer tells the caller nothing of it, and it is
erased with the session. The answer counts what each step deleted only in an org that holds
no labelled row (`label_scope.may_hold_labelled_rows`, decided before the erasure): elsewhere
`rows_affected` is `{}` and `total` 0, since the steps delete the shadow's turns of every
label set, and the evidence turns and chunks a capture stored there, so a count would tell
the caller how many rows the session held that they cannot read. It never counts
`instance_transfers.drop`, which drops the org's transfer bundles whole, read by a platform
admin alone. The session erasure's own receipt counts nothing in any org
(`receipts.uncounted`): `erasure.status`, `erasure.list` and `erasure.request` answer its
state, steps and reason codes with no residue, census, store reached or step rows, and a
residue failure without its counts, and its audit rows keep none, since its census counts
the shadow's turns and the org's transfer rows too. `memory.clear` tombstones
every live head of its filter, and leaves the locked and protected ones, whatever its caller
is served, but reads only rows under the namespace's own name: a head it counts is kept from
its caller only by a removal they do not hold. It answers its counts only where the caller's
scope leaves out no row of the namespace (`LabelScope.leaves_out`, decided before the clear,
which also holds where the removals could not be read, or the org holds more than
`label_removals_max`), and elsewhere `{}` and 0.
`conversation.undo_import` reads, counts and tombstones a batch under both names, a page of
whole turns a call, which holds at most `UNDO_PAGE_KEYS_PER_CALL` threads under a name and
label set, each reconciling its vector rows apart. The removed turns a transcript's
extraction leaves out are read under both names too (`removed_msg_ids`), so a kept turn an
undo removed is not extracted again.

That erasure is an exception to the rule that Loom deletes only what its writer asked to
delete ([invariants](memory-architecture.md#invariants)): the writer of a shadow turn the
caller does not read did not ask for the session's delete. Each way to keep the rule breaks a
stronger one or cannot be built on what a session's state holds:

- A refusal, or a `deletable` cleared because of the turn, tells the caller that the
  session holds a turn they cannot read, which its label exists to hide.
- Leaving the turn behind needs a session erasure scoped by label set. The Postgres heads
  and the `conversation_states` projection carry no label set, so a delete under the
  Postgres authority cannot tell the copies apart, and the erasure census would count the
  turns left behind as residue of a session it erased.

The exception is narrow: it reaches only the derived shadow's turns of the one session
deleted, by a caller who wrote every turn of it they read, the turns an admin's delete of
the session erases already.

Under the Postgres authority the head's key makes a second exception: a copy stored in the
shadow under a key whose head an undo tombstoned reads as removed, though its writer asked
for no removal. A tombstone is terminal and names no label set, so no copy written after it
can be live, and refusing the write would tell its writer as much as the removal does.
Keying the head per copy lifts it; that needs a Postgres migration and a new key for the
projection and every liveness join that reads it.

A turn's row keeps its namespace's retention by the name it is stored under: a shadow turn
takes its org's default, as every shadow row does, whatever its namespace sets. An import
of a new turn is held to its namespace's window and, drawn into the shadow, to the
shadow's as well: one already past either answers `deleted`, before its label set is
recorded. A re-sent import is judged by the window of the name that holds it. A
declassification lifts namespace entries, which no turn carries, so it reaches no turn
(`declassify.NOT_REWRITTEN`).

## One current version per key

A memory key, a record key and a memory id are each one logical row across a target and
its shadow. A write reads the key's live versions under both names (`labels.key_pair`,
`labels.record_pair`; one statement over the two names, the only read of a shadow that
does not take the label condition, so in an org that may hold a labelled row the request
holds its store figures back, as in [reading labelled rows](#reading-labelled-rows)) and
splits them by the request's label scope
(`server.memory.domain.labels.Pair`): `served` is the newest version the scope admits,
under either name, and `hidden` holds the rest. After a rollback both names may hold a
live version; the newest served one wins. Under the Postgres authority the head a write's
commit is checked against is the pair read's version under the name the write lands in, a
tombstoned one included.

- **Compare.** The pin and lock guards, `if_match_sha256` (`absent` matches when nothing
  is served), `memory.record.write`'s `if_record_version`, expiry, `created_at`, entities
  and the reply all read `served` alone. A hidden version is never compared, inherited,
  counted or named: the answer over a key whose only version is hidden is the answer over
  a key with none, but for the row's version and for a pinned and a protected one, whose
  refusal says that the key is held and whether by a pin or by a person's verification, and
  nothing else of it. A `memory.set` draws its version above the key's head under the name
  the row lands in, of whichever label set, so that the row replaces it, and that version
  differs from a new key's when the head's writer's clock ran ahead. Whether `memory.set`
  answers before its verdict reads `served` too, so under the Postgres authority a write
  over a key whose only live version is hidden answers `pending` at its commit, as at a new
  key, where a served version would make it wait. The hidden version under the name the
  row lands in still gets the stub that keeps its search document from serving its readers
  the replaced value: the step after the answer sends it beside the row's embed and before
  the row's document (under the Postgres authority once the lanes published the row), as
  private work, so the request sends and counts what a write at a new key does and no
  `degraded` note or line logged with the request id names a stub that failed. The step
  ends no later than at a new key while the provider call outlasts the stub's send, under
  the Postgres authority the publication and the send, and at most that send later
  otherwise
  ([a verdict reached after the answer](../features/memory/conflicts-and-refusal.md#a-verdict-reached-after-the-answer)).
- **Protect.** Where only people change what a person pinned or verified, a write is judged
  against the protected version of its key under either name, hidden or served, since it
  would serve in its place: an agent's is refused 423 `memory_protected`, which names
  nothing of a hidden one ([memory protection](security.md#memory-protection)).
  `memory.copy_to` and `memory.cross_promote` read the namespace's rules for such a version
  before they store a labelled copy's label state, and their commit judges the copy by that
  read (`review_policy.known`), so a protected version, hidden or served, costs no read of
  its own.
- **Another text.** The commit lets a row through that keeps the text of the head it lands
  over, under the row's name or the other one, whoever may read that head. So the commit of
  `memory.set`, `memory.update`, `memory.update_by_id`, `memory.amend`, `memory.copy_to` and
  `memory.cross_promote` judges each version of the key the request is not served as one of
  another text than a row that repeats it (`admission.unserved`), as does the protection
  check a labelled write makes before its label state. A write that repeats such a
  version's text is answered as any other text is, and it reads nothing more than the
  commit reads for any write: the statements it sends, the figures it counts and the time
  it takes do not tell whether a hidden version holds its text. A head that is not the
  version the request was not served, the request's own row written since among them, is
  judged as it is.
- **Union.** A keyed write stores its own label with the served version's entries and
  removals added (`labels.stored_label`), so a revision reaches no reader the text it
  replaces did not; a write that computes no label (a server-internal one) stores the
  served version's. `memory.consolidate` stores the union of its merged rows' labels,
  at a key no live row it did not merge holds under either name, whatever its label
  (`live_heads_of_key`). The union selects the name the row lands in. That union carries
  no item set, so a consolidation reads its candidates under the per-item mode `none`
  and merges no row whose label carries items. A union is held
  to `LOOM_WRITE_LABEL_MAX_NAMESPACES` where it widens a label (`labels.widened`): one
  that names more namespaces than the limit and than each label it joins is refused
  `label_too_wide`, as a computed label of that width is, and a consolidation cluster
  whose summary label would be that wide fails (`label_too_wide`). A write that adds no
  namespace to a version stored under a higher limit keeps that version's label. The
  union adds entries and removals alone, so the write's audit row carries the label
  fields the write computed, on `memory.set` and `knowledge.upsert` alike.
- **Supersede.** Once the new row is stored, each live version under the other name is
  tombstoned with its vectors and chunks (`handlers.tombstone_unannounced`, `source_trace`
  `superseded:label`), drawn over the version read. What follows the key (a procedure's
  run ledger, the summaries that cite it, its kind records) stays with the new row. The
  tombstone sends no webhook and refuses no value. On ClickHouse it writes no audit row,
  which would name a version the caller may not be served: the write's own row records the
  key. Under the Postgres authority each tombstone is a commit of its own after the row's,
  which writes the hash-only `memory.revision` row every committed version has, under the
  version's own name. It cannot join the row's commit: a commit's idempotency record lists
  every revision it committed and a retry is answered from it, and the erasure and
  refused-value checks judge every row of a commit, so either would answer over a version
  the caller is not served. On `memory.set` a version the caller is not served is
  tombstoned after the answer, as the process's work and not the request's
  (`labels.supersede_hidden`), since a write at a new key tombstones none. The request
  does not wait for it, so it adds nothing to the time `Server-Timing`, the ledger row and
  the write trace measure, and none of its statements, under the Postgres authority its
  commit and the wait for its publication included, counts for the request or records a
  span; in `system.query_log` they carry the op and no request id. On ClickHouse the
  tombstone takes the write fence of the key under the namespace too, as every row of a
  shadow does, so a write of the same key the caller sends while it runs waits for that
  fence (`memory_insert/<key>`), and is refused once the fence's wait runs out, where
  after a write at a new key nothing holds it. That write's latency, and under a stall its
  answer, still depend on the hidden version; the wait lasts the tombstone's fence round
  trips, head read, refusal checks and insert. A process runs at most 64 of these
  tombstones at once; past that the write tombstones the version on the request, before it
  answers, as private work (`labels.supersede_unserved`), and counts it by op
  (`loom.labels.supersede_on_request`): no bound leaves a version live, and the write's
  time grows by that tombstone. The bound is the process's own and not the verdict steps'
  (`LOOM_MEMORY_SET_VERDICT_STEPS_MAX`): sharing it, a later write would wait for and
  answer its verdict because a hidden tombstone is in flight. A failure to tombstone is
  logged for the operator, from no request, and leaves the stored row: writing first means
  a crash or failure between the two leaves two live versions, which reads resolve by the
  served one; the reverse order could remove a version without its replacement. Every
  other write or delete that removes what a key, block, record or address holds under the
  other name removes a row there the caller is not served on the request, before its
  answer, as private work (`labels.remove_unserved`): `memory.copy_to`,
  `memory.cross_promote`, a copy rule's proposal, a share, `memory.restore`,
  `namespace.restore` ([snapshots](#snapshots-restores-and-transfers)),
  `memory.record.write`, the working-memory writes and deletes, `knowledge.delete` and
  `memory.delete` (**Delete** and **Restore**,
  below). It runs where the removal of a served row runs, before the answer, so no row
  written after the answer is at risk from it; a pass with no caller runs it as its own
  work. Its statements, under the Postgres authority its commits included, count in no
  `ch` or `pg` part of `Server-Timing`, no figure of the ledger row and no step of the
  write trace, carry the op alone as their `log_comment` with no request id, and record no
  span. Its notes reach no `degraded`, and the request's memos it reads and fills are
  copies, so no later read of the request runs fewer statements for it. What it logs, a
  failure retiring a removed row's vectors or chunks among it, is logged for the operator
  once it ends, from no request (`diagnostics.private_work` with `logs_apart`), so the
  line carries no request id. A failure of the removal itself is logged the same way
  (`diagnostics.log_apart`), with the op, how many rows stay and the error, and leaves
  what it did not remove for the key's next write or delete. Where the request's
  diagnostics withhold lines (private work around it, or a mirror leg's mark on the
  request, set before the removal or while it runs), neither line names the op, a count, a
  key, the error or its type, which can tell a hold on a row the caller cannot read from a
  store failure: the lines the removal logs are dropped, and its failure is one fixed line
  from no request, the caller's own text, that a removal of rows a request is not served
  failed and they stay, or, for `memory.delete`'s judging of the summaries that cite the
  key, that they were left unjudged. `knowledge.upsert` removes a document at the address,
  under either name, that its caller is not served under its own claim before its row, as
  the same private work (`writes._head_after_removing_unserved`), but a removal there that
  cannot finish refuses the write, and so does a failure ending what a removed head under
  the write's own name left. These reads take a key's, block's, record's or
  address's rows under both names whatever the caller reads: the pair reads
  (`labels.key_pair`, `key_pairs` and `record_pair`, and `source_claims.document_pair`),
  `memory.set`'s read of its key, the working-memory writes' and deletes' reads of their
  block, the copies' and a copy rule's reads of the destination, and the reads of
  `memory.consolidate`'s summary key, a move's version chain, `namespace.restore`'s
  restored keys under the other name and the stewardship ops' memory targets. Each holds
  the request's store figures back where the org may hold a row
  not every reader of its namespace reads, decided before the read and whatever it finds,
  in the read it goes through (`request_work.withhold_store_parts_in`, as in
  [reading labelled rows](#reading-labelled-rows)): its `Server-Timing` and ledger row
  carry no rows or bytes read. What still depends on such a row is listed under
  **Residuals**, below. A proposal retires no fact: it is refused `KEY_HOLDS_FACT` over an
  accepted fact in any version of the key the caller is served, under either name, and an
  accepted version under the other name that the caller is not served stays live. The
  guard reads every identity's facts under both names through the label scope, in one
  statement that stops at the first, so a fact the caller reads refuses the proposal and
  one carrying a removal the caller does not hold refuses nothing. No write stores a
  record in a shadow ([typed records](#typed-records)): a record write and a decision
  write refuse a label only a shadow row carries, and a decision's move copies its records
  between a collection and its mirror. On ClickHouse a record write still reads and
  supersedes the key's active records under both names, so one found under the shadow is
  superseded without folding its fields into the new record; one under a name the caller
  is not served is closed as private work before the new record is inserted; with
  `if_record_version` it holds the key's record lock from its read to its insert. Under
  the Postgres authority a record write reads and supersedes the key's head under the
  namespace it names, in one transaction.
- **Delete.** `memory.delete` deletes the served version and then the version under the
  other name (`source_trace` `deleted:label`), each in a governance removal under the
  target whose record names that version's id and goes with its tombstone (one removal
  when both names hold the same id); the key's run ledger and kind records go once. With
  nothing served it deletes the hidden versions one by one, each in a removal of its own
  whose record names its id, with no webhook and, on ClickHouse, no audit row, and answers
  as for a missing key. Those removals, and that of a version under the other name the
  caller is not served beside a served one, run as private work
  (`handlers._delete_unserved`), so the request sends and counts what the same
  delete over none of them does. When a version's record cannot be written, it and the
  versions after it stay while those before it are gone, and when one of its writes
  fails what it did not remove stays; either way it still answers as for a missing key,
  since an error would say the key holds a version, and judges the summaries for the
  versions that went. The `agent="*"` fallback runs over served versions alone.
  When the version under the other name cannot be tombstoned, or its record cannot be
  written, the summaries are judged all the same, and the delete fails only when that
  version is one the caller is served, which reads serve next; one it is not served is
  logged for the operator from no request and stays for the next delete. A record that
  could not be written, or a refusal of that version's tombstone (a protection placed
  since the delete's check), fails it with a plain `BACKEND_UNAVAILABLE`, not
  `governance_outbox_unavailable` or the refusal, which say nothing changed, since the
  served version is gone. A version only a person may delete refuses an agent's delete
  when the agent is served it, and otherwise stays, in no removal's record.
  The summaries that cite the key, read under both names, are judged once, after every
  version of the key is tombstoned, on every live version of their sources under either
  name, whoever deletes, so what a delete removes never depends on what its caller
  reads; the reply counts the ones the caller reads. A version that stays (one only a
  person may delete, or one whose removal failed) is a live version there, so the reply's
  counts then tell the caller that the key still holds one. A delete that answers as for a
  missing key leaves the summaries the caller reads as they are. The cost is one bit:
  a summary the caller reads whose other source is live only in a version the caller is
  not served is downgraded, not tombstoned, so its state and the reply's counts tell the
  caller that such a version exists. A summary `memory.consolidate` builds carries its
  sources' labels, so this needs a source labelled after its summary was built. Judging
  on the served versions alone would instead let a caller without the label tombstone a
  summary whose evidence its readers still hold. `memory.unpin` answers a missing key
  when nothing is served.
- **Residuals.** A write or delete over a row its caller is not served still differs from
  the same call over none in these, each described with its rule:
  - **Time.** A removal on the request adds its time to the response time and to the
    ledger row's timings.
  - **The `memory.set` fence.** On ClickHouse, below the process's bound, the tombstone
    runs after the answer, and a write of the same key sent while it runs waits for the
    key's write fence (**Supersede**).
  - **The 423 over a protected version.** Where only people change what a person pinned or
    verified, an agent's write that would replace such a version under the other name is
    refused 423 whether or not the agent is served that version (**Protect**).
  - **`namespace.restore`'s `skipped_protected`.** Where only people change what a person
    pinned or verified, `namespace.restore` leaves out a restored row whose key's head
    under the row's own name such a person stands behind, and a restored fact row over
    such a head under the other name unless the head under its own name is newer and
    served, and counts each in its answer's `skipped_protected`, whether or not the caller
    is served that head (`snapshot_rows.without_protected`, which reads both names
    whatever the caller reads).
  - **A share's protection-rule read.** A share reads the namespace's protection rules for
    a version under the other name that a person stands behind, served or not
    (`protection_gate.refuse_early`), a statement its request counts.
  - **The `dependents_*` counts.** A summary a `memory.delete` caller reads whose other
    source is live only in a version the caller is not served is downgraded, not
    tombstoned, and a version that stays counts as a live one (**Delete**).
  - **The governance records.** Each version a `memory.delete` removes that its caller is
    not served goes in a governance removal of its own whose record names its id, except
    one with the served version's id, which goes inside the served version's removal
    (**Delete**); the request counts none of it. A document a write or delete removes that
    its caller is not served goes in a removal apart from the call's own, whose record
    names its address; a `knowledge.bulk_add` batch puts the hidden documents it removes
    in one such removal, whose records name their addresses, and removes each alone after
    a refusal one of them causes.
  - **`knowledge.upsert` over a hidden document.** A write over a document at the address,
    under either name, that its caller is not served is refused where that document's
    removal cannot finish, and a write at an address that holds no such document lands:
    422 `row_key_held` under a hold on that document, 409 over one that moved or that
    ClickHouse does not hold, 503 where its holds cannot be read, or the removal's own
    error. A row stored beside or above a document that stays would leave that document
    current. Over a hidden head under the name the write lands in, removed by the write or
    deleted before, the write then ends what that head left
    (`document_effects.end_left_behind`): a failure there refuses the write too. A
    `knowledge.bulk_add` entry over such a head whose removal cannot finish is refused
    alone, as a single write is; holds that cannot be read or an unfinished erasure refuse
    the whole call, and so does a failure ending what such heads left, since the batch
    ends them all in one wave (**Documents**).
  - **A head ClickHouse does not hold.** Under the Postgres authority, a
    `knowledge.delete` refuses 409 `head_unpublished` (`head_refusal`), or answers
    `conflict` when guarded, over a head above the row it read that ClickHouse does not
    hold, whether or not the caller is served that head, in two cases. Over a live row it
    is served, under either name, the commit of that row's tombstone refuses over the
    head, where the same call with no such head answers `deleted`; the delete judges the
    head above only where it is served no live row. A name holds one head per address,
    so the tombstone could land only by replacing that head, deleting a version no read
    serves and Postgres alone holds until the reconcile publishes it. Answering `deleted`
    without it would leave the row served to every reader until then. So the refusal
    stays, as `row_key_held` does for a write
    ([kept versions](#kept-versions-and-sharing)), and says nothing of the head's label:
    a guarded delete's `conflict` names the row the delete read, with the `note` that
    reading again changes nothing, whoever is served the head. Served a document under
    the derived shadow, it refuses when its read of that document under the claim finds
    no live row it is served, since a head read so carries no label set
    ([storage authority](storage-authority.md#knowledge-documents)). A
    `knowledge.update_metadata` of a live row its caller is served is refused at the
    commit of its row in the same way, 409 `head_unpublished`, or a `conflict` with that
    `note` when guarded, from the same reads, whoever is served the head.
  - **A copy rule's key.** A person's preview and the owner's run take a row at the key
    that their caller is not served for none: a copy of the source decides nothing and a
    proposal over it takes a new id, and a row of another identity, or another memory
    under the other name, holds the key against nothing and stays as it is beside the
    proposal ([copy rules](copy-rules.md#outcome)). Still, another memory at the copy's
    identity under the name the proposal lands in refuses it at the write as `collision`
    whether or not the caller is served it, as one written there since the preview does:
    the proposal would replace it, and a run replaces only the source's copy. So does a
    lock or a pin on a hidden copy the proposal would write over or supersede. A requested
    run judges every row, since it writes on the owner's standing, and so does a service
    account's preview, so a row the service account is not served can decide
    `collision`: an outcome a copy decided answers so, and a live row that is not the
    source's copy refuses so. A scheduled run, which has no caller, judges every row too,
    so it refuses as `collision` a candidate that a person's preview, not served the row
    that holds the key, answers `would_apply`. A reader of the destination who sets that
    preview beside the scheduled run's audit row, or beside the run record's `applied`,
    which every viewer of the destination reads, learns that such a row is there. A
    proposal the owner's run wrote beside an accepted copy it is not served leaves two
    live copies of the source across the two names, and a call that reads both is
    answered by the accepted one. The bound of 25 undecided proposals counts only those
    every reader of the destination reads, so no other proposal defers a match or makes a
    run `waiting`. Each other label holds 25 of its own, which a write judges by the
    proposals of its copy's label alone: a caller of the run who is not served that label,
    such as the owner where their copy's label names a removal or a namespace they are not
    served, or a requester who reads the source, can learn from a match deferred so that
    the rule holds 25 proposals of that label. A match deferred so keeps its place, and so
    does a match whose write of such a copy is refused after its label had room, unless
    the destination's blacklist or a kind's row refused it, which every run judges before
    any label's bound: a place handed on would let that label's bound decide which later
    match is written, a copy of another label, whose readers need not read the first,
    among them. The cost is that such a refusal holds its place for the rest of the run,
    and in every run where it repeats: collisions at the write with memories the caller
    does not read, locks or pins on the copies a write would replace, or values an earlier
    deletion in the destination refuses can stop the rule's later matches until its
    conditions are narrowed ([copy rules](copy-rules.md#refusals-and-failures)). A write
    that replaces or supersedes a proposal every reader reads waits for no label's bound.
    So whether a run writes a proposal turns on no label's bound but that of the
    proposal's own label, and no count of its record turns on any. The run's audit row
    carries every label a write of the run computed for a copy, and a write computes its
    copy's label before it judges that label's bound, so the row carries the label whether
    its bound deferred the match or not: only a reader of the label, who can count its
    proposals, is served the row. Under the ClickHouse authority a run on another replica
    within its watermark poll of a new label set (`acl_watermark_poll_seconds`) may not
    read the proposal just written under that set, and writes the source's proposal again
    over it, one more version and audit row.
  - **A move's `old_edges_kept`.** `memory.move` answers `old_edges_kept: false` when only
    a row its caller cannot read keeps the old key's edges, so a live link out of the old
    key beside that answer tells the caller that such a row rests there
    ([accepted](#every-rewrite-carries-them) with the move's rule).
  - **A consolidation's key.** `memory.consolidate` writes its summary at the model's key
    only when no live row the merge did not read holds that key under either name, one its
    caller cannot read included (`consolidate._summary_target`). Otherwise the summary
    lands at the cluster's own key, `<key>-<hash>`, so the key it lands at tells the
    caller that such a row is there.
- **Version delete.** `memory.delete_version` removes the version its caller is served.
  Its check then reads the key's newest version from the key's history under the name that
  version is stored in, whatever the caller reads, so a write it did not see, of any label
  set, is written back above its tombstone. Its recovery, which writes a missing tombstone
  again, first reads the key's head under the name that version is stored in, whatever the
  caller reads: a scope of the bare shadow reads every label set there, and the request's
  scope of the namespace itself reads the shadow rows the caller reads too, and would pick
  a served one of those over the namespace's own head. In a request the check judges each
  row it read whatever the caller reads by the request's label scope of the target
  (`handlers._caller_served`), which also leaves out a version of the namespace itself
  that carries a removal the caller does not hold, and no audit row of the call takes the
  label of a row the scope leaves out, not even from the comparison of another remover's
  tombstone with the delete's own. A head the scope leaves out answers as no head:
  `found=false`, with the statements of a key with no head. A newest version the scope
  leaves out answers `found=false` too, as another remover's tombstone does, and is still
  written back above the tombstone as a served one is, so the other writer's write stays.
  Those two send different statements, so every answer of a key that moved on, and every
  recovery that reads the head, holds its store figures back
  (`request_work.withhold_store_parts`): neither its `Server-Timing` nor its ledger row in
  `loom.agent_events` carries a statement count, rows or bytes read. Two channels can
  still tell them apart, and a recovery's hidden head from no head, whose read returns a
  row in one case and none in the other: the response time, with the ledger row's timings
  (`latency_ms`, the stage timings and `out_ch_share_wait_ms`), and `cost.summary`, whose
  `compute_cpu_s` joins the ClickHouse CPU of each request. A later `memory.history` of
  the key answers as it did before the call, since the check writes back the row that was
  already the key's head: a head the caller is not served hides the key's history, as the
  head check of every read of the past has it. A scope that cannot be loaded fails the
  check, which stays owed. A call that finds no head it is served may be the retry of a
  delete that answered the deferred 503: it looks up the check that delete owes under the
  namespace and under its derived shadow, where the check of a labelled version is filed,
  and runs it only when the caller is served the removed version, whose label it then
  notes; for any other caller it answers `found=false`, as for no check, and leaves the
  check owed. Until the caller is known to be served that version, a failure (a backend
  that fails, or a write ClickHouse has not received within the wait) answers
  `found=false` the same way, for a served caller too, with no `deferred` audit row, and
  the worker finishes the check: a 503 there would tell such a check from none. A delete
  that stands puts back the chunks the removed version shares with the key's other values,
  read whatever the caller reads, so a value the caller is not served keeps its chunks,
  which search serves by the label columns each chunk keeps. Such a call and the restore
  hold their store figures back whatever they find, as a check of a key that moved on
  does. The `delete_version_check` worker, which finishes an owed check for the system,
  has no caller and judges every row it reads.
- **Own writer.** `memory.update_by_id`, `memory.delete` and `memory.unpin` also admit the
  caller's own versions (`label_scope.OWN_ACTOR_COLUMNS`: the `actor` column of
  `loom.memory`), so the writer of a row its reach no longer admits may revise or delete
  it. Reads never take this clause: the writer still cannot read the row.
- **Ids.** `namespace_for_id` maps each stored namespace to its target, authorizes the
  target and returns it, so an id held under both names resolves to one namespace; the
  fetch then applies the label condition.
- **Restore.** `memory.restore` routes by the key's head as the request's label scope
  serves it under either name (`get_by_key`): a deleted or retired version stored in the
  shadow comes back there, its search row with it, and a head the caller is not served
  answers as a key with no version. Once the restored row is in, each live version of the
  key under the other name below the restored row's version, read whatever the caller may
  read, is tombstoned as a keyed write supersedes it (**Supersede**). The versions are
  split by the request's label scope of the target, read whatever the key holds: one the
  caller is served is judged and tombstoned on the request, and one it is not served is
  judged and tombstoned as private work (`restore._supersede_unserved` through
  `labels.remove_unserved`), so the request sends and counts what the same restore of a
  key with no such version does. That judging includes the read of the namespace's
  protection rule, which only a version a person stands behind takes. A plain
  `memory.set` takes no key lock, so a version it stores under the other name after the
  restore's row outranks that row and stays. A kept version stays, a kept restored row
  supersedes none, nor does a row restored `superseded` (a retired row a by-id tombstone
  removed), which serves nothing; a restored proposal retires no accepted fact, and a
  version only a person may change stays when the call is not a person's, as a delete
  leaves it; a failure to tombstone is logged, from no request for a version the caller is
  not served, and leaves the restored row. The retry of an Undo whose restore landed
  supersedes the same way below that row's version, since the Undo's record names the
  row. A plain restore that finds the key live with no Undo to finish
  stores no row and supersedes nothing: it cannot tell a restore's row whose answer was
  lost from a live head no restore wrote, such as one `namespace.rollback` reinstated
  beside a version under the other name. A restored duplicate or conflicted row keeps that
  status only while an original or a peer the request reads, under the target or its
  shadow, still stands behind it; one the caller is not served decides nothing.
- **Redact.** `memory.redact` of a version stored in the shadow checks its caller at
  `ADMIN` on the target, which also files the call, its policy gate and its governance
  record. A lock on the key's live head under either name refuses it, and the refusal
  names the lock's details only when the caller's scope of the target admits the locked
  head; only the head under the version's own name is refused as the version itself. The
  version is scrubbed whether or not that scope admits it, as `memory.delete` removes a
  version it does not serve. One the scope does not admit is answered as a missing
  version, `redacted=false`, whatever refuses or fails on the way, a policy that denies
  `memory.redact` included, with no degradation note and no `memory.redacted` webhook, as
  a delete announces no version it does not serve; a failure is logged with the version's
  org, id and number for an operator to scrub it again. A kind's records are stored under
  the target with the rows they are written with, and carry no label that names a
  namespace (a write that would store a kind's row apart is refused, as records are), so
  the scrub purges them there and pairs each with the key's versions under the target
  alone, by its stamp and its text. A record goes when the version it was written with is
  redacted, by this call or an earlier one, unless that version is of the run of copies of
  the target's live head. A version no redaction scrubbed keeps its record whatever text
  the record states, and a record that could be either of two versions with its text goes
  only once both are redacted. A record whose text no version under the target holds, as
  one a previous build wrote beside a version it stored in the shadow, is paired with no
  version there, and one an erasure scrubbed is paired by the stamp it was first written
  at, which the erasure's rewrite keeps, and goes only with a call that redacts the
  version it was written with, which a removal an earlier redaction left pending for it
  waits for. A version stored in the shadow is paired with no record and keeps none, so
  no shadow version but the one redacted, served to the caller or not, changes which
  records go or the count, which takes the purged records the caller's labels admit, by
  each record's removal entries and, under ClickHouse, by those of its writer's newest
  memory row at the key, as a record read judges it (`record_query.hidden_records`). A
  redaction of a shadow version names its text: a record that states it and no text of a
  target version goes, and one whose text a target version holds, a declassified copy's
  for one, is paired with that version. A request to change the memory is filed under the
  name of the head it was refused on or under the target a caller names, so the key's
  requests are purged under both names. A definition's drafts and plans are filed under
  the target and scrubbed there, unless the key's live head stored under the target still
  serves the text. A head in the shadow spares none, whoever calls: drafts kept for it
  would stay listed to every reader of the target while the only live version of their
  text is one those readers are not served, and what the redaction leaves does not depend
  on the caller's labels. A reader of the label who redacts an older copy of the shadow
  head's text therefore loses that text's drafts and plan item, where a key with no shadow
  keeps them. A head stored under the target spares them even when a removal the caller
  lacks hides it, as for a key with no shadow, so the drafts kept then show that a version
  the caller is not served holds the text.
- **Names.** The key lock, the record lock and the document source claim hash the
  target's name, so a write to a target and one to its shadow serialize on one name, and
  a build that never writes a shadow takes the same name. A build that stores labelled
  writes in a shadow ships with these names. Blacklist patterns are looked up on the
  target. `blacklist.sweep`, and `blacklist.add` with `sweep`, match the namespace and
  its shadow, or every namespace of the org for an org pattern, and count, announce and
  record in drop rows only the matches the caller's scope admits: the rest (a shadow row
  it may not read, and for an org pattern a mirror's or code store's row) are tombstoned
  unannounced, as a delete removes a version it does not serve. A failure over those is
  logged and answered as if they had not matched. Their tombstones run uncounted in the
  request (`ch.uncounted_in_request`), and no audit row of the request takes their labels
  (`audit_label.unnoted`), so the call's ledger row keeps its arguments and its
  idempotency row reads as for a sweep without them. The match reads their bytes, so
  every sweep holds its store figures back (`request_work.withhold_store_parts`): neither
  its `Server-Timing` nor its ledger row carries a statement count, rows or bytes read.
  Under the Postgres authority the match reads every live head of the scope, the
  namespace's and its shadow's, or every namespace of the org, with the label columns
  each is judged by, in statements that run uncounted in the request too, since how many
  it takes grows with the heads the caller cannot read. Its governance removal record
  names the pattern alone, and a sweep writes it whatever it matched, on either
  authority, so whether a record exists says nothing of such matches either. Two channels
  can still tell. The response time, with the ledger row's timings (`latency_ms` and the
  stage timings), grows with their tombstones, far more than for `memory.delete_version`:
  one call tombstones up to 5,000 of them, each part of 500 a protection read, a head
  read and an insert, and under the Postgres authority it grows with every head of the
  scope its match reads. On ClickHouse the match query's CPU, which grows with the
  matches it sorts and returns, is the request's, and `cost.summary` joins it to the
  request by its id.
- **Documents.** A source address is one document across a target and its shadow
  (`source_claims.document_pair`). `knowledge.get` serves the newest document the request
  admits under either name; with `include_superseded` it serves a deleted one only when
  no live one is served, since the tombstone a removal writes outranks the live document
  under the other name, and judges its protection and write mode by the target's rules
  wherever it is stored, as a list and the document's writes do. Each name's head is read by
  address under every label and judged after the read, and what the shadow's read costs
  depends on what the shadow holds there: the bytes of its first statement and, under the
  Postgres authority, the statements a head owed, unbacked or headless takes (the purge
  records, the text, a read at sequential consistency). So inside a request every read of a
  shadow's document heads by address through `documents._newest`, `document_heads` or
  `revision_heads` runs uncounted (`ch.uncounted_in_request`): as private work, in no
  `ch` or `pg` part of `Server-Timing`, the request's ledger row or its write trace, its
  statements in `system.query_log` under the first word of the query tag (the op), with
  no request id, and its log records logged once it ends. Its memos and its notes of what
  it served stay the request's: `revision_heads` takes the label scope it judges a
  shadow's heads by, its target's, before the read, whatever the shadow holds. That
  holds for `knowledge.get` (`source_claims.served_document`), the heads `served_heads`
  and `served_documents` read, those a citation check and a proposal's document source
  read (`served_document_heads`), the rows `documents.label_split` judges, the heads of the
  documents a write cites (`document_reads.readable_heads`), those an item link's hits
  are placed by (`item_links_read.head_rows`), the pair every `knowledge.upsert` and
  `knowledge.delete` reads (`source_claims.document_pair`) and a write's own reads of its
  shadow head. A row the caller's labels hide there adds nothing to those counts, and
  neither does a row it is served; only the request's time grows with the statements a
  hidden head takes. The target's read counts, and takes its head at an address whatever
  label columns it carries, so `served_document`, `served_heads`, `served_documents`,
  `label_split`, `readable_heads`, `head_rows` and the other reads that judge a target's
  heads after the read hold the request's store figures back by the scope and the org, or
  by the org alone where no scope is taken before the read
  ([reading labelled rows](#reading-labelled-rows)). Under the Postgres authority it
  counts its read of heads and its first statement alone: every statement past them,
  which confirms a head owed, unbacked or headless, runs uncounted in a request whatever
  the head is (`documents._confirm`, and the read again of `document_heads`), so a
  target's head the caller is not served adds no counted statement either
  ([storage authority](storage-authority.md#knowledge-documents)). Those statements leave
  no span or metric for a served head too, such as the text read of the caller's own head
  still owed right after its write.
  A worker pass reads for no caller, and counts its reads of a shadow
  where it counts its work. `knowledge.upsert` unions the label of the document its
  caller is served, read before the address's claim since the label decides where the
  write is stored. Once its revision is published, it removes a document under the other
  name that its caller is served when that one is older, read again under the claim; a
  newer one stays, and reads resolve the two by the served one. A live document under the
  other name that the caller is not served goes under the write's own claim, before its
  row (below), so whether the write takes the claim again, and what it reads there, never
  depends on a document the caller cannot read. That removal, its reads included, runs as
  private work, so the request counts what a write at an address that holds none counts;
  its notes reach no `degraded`, it fills copies of the request's memos, and what it logs
  is logged once it ends, from no request. A removal that cannot finish refuses the write,
  and so does a failure ending what a removed head under the write's own name left
  (**Residuals**). Over a head under the write's own name that the caller is not served,
  removed or deleted before, the same private work reads that head whole under the claim
  when its version moved or it names a person, ends what it left
  (`document_effects.end_left_behind`), takes that end back when the write's row is known
  not to have landed (`EndedLineage.take_back`), and retires the head's held rows once the
  row is in (`screening.retire_unserved`); a failure taking back or retiring is logged for
  the operator from no request with the error's type, or, where the request's diagnostics
  withhold lines, as a fixed line that names no error. A `knowledge.bulk_add` batch does
  the same over every head it stores over that its caller is not served: it removes the
  live ones in one commit of their tombstones and reads the addresses again as that
  private work, logs a head that stays from no request, places none of their held values
  again in its own documents, and retires their held rows as a single write does, in one
  statement for all such heads. `knowledge.delete` deletes the served document, then the
  other name's. With none served it runs as for a missing document: a head under the
  namespace the call names that the caller is not served, live or deleted, reads as none,
  as does a tombstone a labelled write left there when it moved the document into the
  derived shadow under a set the caller does not read ([reading a shadow](#reading-a-shadow)),
  and the chunks at the address there are that head's, not orphans, so these steps retire
  none of them. The delete sends the statements a missing document's sends, the head check
  under Postgres included, but for the confirm reads the Postgres authority sends for a
  head in its state, and answers as for one. Under Postgres a head there above the row the
  delete read, one ClickHouse does not hold, refuses the delete 409, or answers `conflict`
  when guarded, when the caller may be served it. One that carries a removal the caller
  does not hold reads as none, and the delete runs over what ClickHouse holds below it as
  with no head above, but for the address's chunks, which it counts and retires none of:
  they may be that head's own at any version, as a metadata edit keeps an older version's
  and a deleted head can leave some below its tombstone, and stay for whoever is served
  it. A deleted row there the caller is served is deleted again with its dataset snapshots
  up to its version, as with no chunks there, and a row the caller is not served reads as
  none. Once those steps answered, still under the address's claim and before the answer
  goes out, it removes the hidden documents with their chunks as private work, as a delete
  served a document removes the hidden one beside it. A deleted head the caller is not
  served is left: what its delete left behind, chunks or a dataset snapshot, goes with a
  delete by a caller served it. The target's legal holds cover the address under both
  names: the delete checks them before its claim on the address and the target's head,
  read through the request's label scope, so a head the caller is not served reads as none
  and a hold reaches a hidden document only by its address, as it reaches a missing one;
  under the claim it checks them again on the own source tags of a served shadow document,
  the one it deletes or one it removes with the target's, since a removed one a hold kept
  would be served next. Its governance records are filed under the target. A document
  removed unserved goes unjudged and unannounced, and one a hold covers stays and is not
  named. A failure removing a document the caller is not served is logged from no request
  and leaves it, so the answer is unchanged. A served document under the other name that
  stays fails the call, since it would be served next: a hold placed since the check keeps
  it (423), as do holds that cannot be read (503), a head that moved since its read or one
  ClickHouse does not hold (409, [storage
  authority](storage-authority.md#knowledge-documents)) and a failure removing it. A
  tombstone that committed with its publication still owed removes the other documents as
  one that published does, then answers 503 `PUBLICATION_PENDING`.
  `knowledge.bulk_delete` removes at each address what `knowledge.delete` removes there.
  It reads each address under the target and the shadow, the shadow's read uncounted
  whatever the caller's scope reads there, and deletes the served document under the name
  it is stored under, judged by the target's rules. An older document under the other name
  that the caller reads, which reads would serve next, is judged with the served one, so a
  protected one refuses the call first, and goes once the call's passes went, under a
  governance removal of its own and with its chunks uncounted, the target's holds read
  once for all of them; one that stays fails the call as it fails `knowledge.delete`.
  Beside a person's kept version nothing else goes. An address where the caller is
  served no live document answers as a missing one, judging and counting nothing of a
  hidden document, and is read, checked for a head ClickHouse does not hold and counted as
  a missing one is, its figures dropped. Once the passes decided the answer, still under
  the claims and before the answer goes out, the live documents the caller is not served
  at the named addresses, beside a served document or at an address served none, go as
  private work, with one read of the target's holds and one commit per name: a hold on one
  keeps it, and a failure is logged from no request and leaves it, so the answer, the audit
  row and every figure the request counts are those of the call without them. The target's
  deleted head at an address served no live document is judged by the request's scope too,
  and one the caller is not served, or one a labelled write left whose moved row the caller
  does not read, reads as no document: the call does not delete it again, so the chunks left
  below its tombstone are neither retired nor answered, its datasets stay, and its
  governance record goes as for an empty address. Under the Postgres authority a head of
  the target above the row the call's read of the address answered, one ClickHouse does not
  hold, is judged by the removals its head read returns. At an address where the caller is
  served no live document under the target, one it is not served refuses nothing: the
  address goes as it goes without that head, left as it is where the read answered a hidden
  head, and deleted again where it answered a deleted head the caller is served. One it is
  served refuses the call 409. The chunks at an address under a head the caller is not
  served, live or deleted, are neither answered nor retired, so the address answers as one
  that holds none, and they stay for whoever is served that head. A served deleted head
  deleted again below a head the caller is not served has its datasets cleared by a read of
  the dataset ids up to the version it retires (`datasets._ids`), so the hidden head's
  catalog row adds no statement. One residual stays: any such head over a live document the
  caller is served refuses the call 409, served or not, as the commit of that document's
  tombstone would, where the same call without the head deletes the document. The request
  holds its store figures back from its first statement in an org that may hold a labelled
  row,
  since its hold check before the claims and the target's read under them take each
  address's head whatever label columns it carries. It checks the target's legal
  holds as `knowledge.delete` does, before its claims and again on the own source tags of
  each shadow document it deletes, and deletes the served shadow documents in a
  commit of their own before the
  target's, so a refusal of the second leaves the first in place and removes nothing
  after them: the call can partly succeed, and a resend of it then deletes the target's
  document at an address whose shadow document went, which `knowledge.delete` removes in
  its first call. A pass whose publication is still owed lets what follows it run, the
  removals after the passes included, and the call then answers 503
  `PUBLICATION_PENDING`; a refused target pass answers its own refusal instead, since a
  committed 503 would tell the caller the target's documents went. Its
  governance record is filed under the target. The in-process removals that call it (a
  privacy removal's tombstones, a source's retirement, a released hold's deletes) delete
  the target's documents whatever a reader may see. `knowledge.update_metadata` edits the
  served document under the name it is
  stored under, judged by the target's rules and held by the target's required suites, and
  answers a document the caller is not served, before the claim or under it, as missing; an
  edit of one stored in the shadow that names a document in `replaces` is refused 422, as a
  labelled write is, and an empty `replaces` there changes nothing.
  `knowledge.dataset_approve` reads the target's document and judges it by the request's
  scope of the target, before the claim and under it. A document the caller is not served
  at the first read answers as missing (`found: false`): the approval reads nothing
  further, judges no rule, refuses no stale snapshot or unknown column and writes
  nothing. One hidden only under the claim answers as a document deleted there does: no
  catalog row is written, and a retype's rows, written before the claim, are deleted.
  The first read takes the document whatever label columns it carries, so the request
  holds its store figures back by the scope and the org before its first statement
  ([reading labelled rows](#reading-labelled-rows)). The approval notes the document it is
  served at each read, so its audit row carries that document's label.
  `knowledge.dedup_resolve` retires the served document under the name it is stored under,
  leaves a live document the caller is not served as it is, and judges a deleted one the
  caller is not served as none.
- **Document restore.** `knowledge.restore` reads the newest row at the address
  under the target and under its shadow, whatever label columns each carries, and judges the
  address as `documents.label_split` does, before any answer names a row and again under the
  claim: by the live rows under either name, else by the newest deleted one, leaving out
  first a person's kept version the scope does not admit (`label_scope.holds_kept` over the
  row's entries), as `Pair.others` leaves it out. It answers by the newest judged row the
  request's label scope of the target admits, and restores a deleted one under the name it
  is stored under, with its label, its record filed under the target with the label, which
  names the shadow for a document stored there (`audit_label.subject_field`), so only the
  label's readers list it, the target's required suites holding it, the target's erasures
  fencing it, its privacy records read under the name it is stored under and the target's,
  since an erasure of a derived document files them under the shadow and a source under its
  home, so one removed for privacy answers `purged` until its purge runs, and, for a copy
  the sync stored there, the target's registration of its source deciding whether the copy
  now lives in the mirror. A kept version so left out decides nothing for a caller not on
  its kept side: the shared version under the other name is restored beside it, the pair a
  kept write leaves, and the answer is the one the address gives with no kept version. Past
  such a kept version, a deleted row is never written back while a live document stands
  under the other name, such as the unlabelled tombstone a labelled write left under the
  target beside its document in the shadow: a caller the scope admits to that document is
  answered `live` with it. A judged row the scope leaves out (a label set it does not read,
  a removal entry its caller does not hold, or, while the removals are unread, any entry
  whose holder it does not hold) answers as an empty address and takes nothing from the
  hidden row: `not_found`, or `purged` with the cause, time and `doc_id` of the address's
  newest privacy record filed under the target, which holds no label; the shadow's records
  are not read for it. Nothing is restored, and a newer tombstone there over an older one
  the caller reads answers so too. The audit row of a call that names a labelled row carries
  its label. The target's read's bytes would tell such a row from none, so the request
  holds its store figures back where the org may hold a labelled row
  (`request_work.withhold_store_parts_in`), decided before the read; the shadow's read runs
  uncounted. A head that a writer taking no claim
  stored at the address since the call read it is answered as none, as a deleted one is,
  when the caller is not served it: in the conflict of a guarded
  `knowledge.delete` or `knowledge.bulk_add` entry refused at commit, in a re-delete's
  answer when the address was written again meanwhile, and when a delete's read of the head
  under the claim finds it, where the delete, guarded or not, leaves that head and runs as
  for no document there. A list reads the parse records
  and open marks of its documents, which hold no label column, under
  `label_scope.read_names`, keeps a mark only when the condition admits its document, and
  a shadow's open mark only when it also admits the mark's episode
  (`document_marks.served_open_rows`); it matches protection rules, `protected_prefix` and
  the items under stewardship of a stale or `mine` list by the document's target. The
  repositories a stale list, an inspection's anchor and repository totals and the document
  check read as a namespace's scope are those of the live parse records of the live
  documents the condition admits under either name, under a scope that keeps every row
  too (`document_parses.repos_of_namespaces`), so a hidden document, and the record a
  document left where it was deleted or moved into the shadow, name no repository and
  take no place of the cut. `exclude_replaced` leaves out a document under either name
  that a live replaces edge names by the name it is stored under, as a get's
  `replaced_by` matches it, and counts only an edge whose
  declaring document no label hides from the caller: one the condition admits, or a plain
  document of another namespace that carries no removal entry, which a get names
  `readable: false` to a caller without a grant there. A document of another namespace's
  shadow, or one there that carries a removal, is one the list's scope cannot judge, so
  its edge leaves nothing out (`document_links.replaced_targets_sql`).
  `links_read.serve` names a replacer a label hides from the caller nowhere, not even as
  `readable: false`, on a get, a search page,
  a list row or a mark's history: it judges each replacer's newest row, a deleted one
  included, by the label condition before anything else (`documents.label_judged`) and
  leaves a hidden one out with its edges, with no reach check and no titles read, while
  the `replaced` close its write made stays on the mark, naming no replacer or writer. A
  replacer the condition keeps in a derived shadow is reached through its target, as a links read
  reaches a shadow's row (`link_targets.reached_rows`), so a caller who holds its set and
  reads the target is served its address under the target and its title. Each replacer
  the caller reads is noted on the run's record beside the reply's own rows
  (`request_work.note_served_aside`), so a reply that noted no row of its own keeps its
  fallback
  ([recording the labelled rows a run read](#recording-the-labelled-rows-a-run-read)),
  with the label columns the label check read of the row whose title the reply serves, or
  without them, which records what any row of its namespace could carry. The reverse read
  and every read of the replacers are private work (`item_links_read.uncounted`). The
  label check builds the scope of a namespace that only a hidden replacer may bring in,
  and the read that finds whether a replacer the caller cannot read is live
  (`links_read._live_apart`) and a search's `current` prior (`links_read.superseded`)
  read replacers of which nothing but their liveness is served: what the scopes of all
  three note stays with them (`namespace_labels.judged_apart`), so a hidden replacer
  moves no statement count, store part of `Server-Timing` or figure of the ledger
  row and adds no audit row, recorded check, entry of the run's record, mark of a
  read of a mirror or `degraded` entry and takes no count off the `include_per_item`
  entry, while a check that could not be verified still marks the answer as the
  server's, as a label check or a search prior's read that fails does, taking the
  replacers it was to judge as hidden. A list of deleted documents (`knowledge.list`
  `deleted_only`, `documents.list_deleted`) judges each address as `documents.label_split`
  does: of the newest row under each name, whatever label it carries, the live rows, else
  the newest deleted one by version. Unlike `label_split`, it leaves out a newest row of
  the shadow that is another person's own kept version, of a set the request does not read
  (`label_scope.unkept_and`), as a document read at a past time does, so every other
  reader judges the address by the shared document. It lists the address once, by the
  judged row, only when the row is deleted and the request's label scope admits it. So an
  address deleted under both names is listed once, a deleted row beside a live document
  under the other name, such as the tombstone a labelled write leaves under the target, is
  not listed, and a newer deletion the caller cannot read keeps an older one it reads out:
  such an address takes no place on the page and moves no cursor, as one that holds
  nothing. The statement judges across the names only the addresses the shadow holds a row
  at, and reads their rows and the target's whatever the scope hides, so the request holds
  its store figures back by the scope and the org
  (`request_work.withhold_store_parts_under`). A write counts a live replaces edge naming a
  document it writes or affects only when its writer's scope over the declaring document's
  own namespace admits that document, and the follow leg, the links leg and a worker's
  parse, which write for no one, count every live edge (`link_targets.replacing`,
  [living documents](living-documents.md#replaces)). Mark
  state is shared by every reader of a document: a mark closed because a live document
  replaces it (`how: replaced`) is served closed to each reader of the target, one who
  cannot read the replacer included. The close is made in the replacer's writer's name,
  and a read names that writer (`by`, `by_kind`, `by_channel`, on the mark and on each
  part) only when it served the close's edge as one whose replacer the reader reads
  (`marks_read._names_closer`, after `links_read.serve`). To a reader a label hides the
  replacer from or one who cannot read it, and on a read that did not serve the edge (one
  that reads no replacers, or an ended edge outside a history), the close names no one, so
  a replacer one writer wrote answers as one another wrote. The document check counts a
  `replaced` close under no closer for every caller, as a close event names no edge to
  judge (`check_rules.precision`). What remains is the close itself: such a reader is
  served the target without the marks the close ended, and a mark's history tells it that
  the document was replaced and when, never by which document or whose write, so the close
  and its time still show that some replacer exists. The close is not judged again for
  each reader because what is stored no longer holds the marks a world without the
  replacer would serve. The close writes the mark's closed version over its open row,
  which every list and count of open marks reads (a stale list, the worklist, reminders, a
  namespace's open counts, an inspection's totals, the document check), adds the close
  events an inspection and the document check count, and stores the close's time as the
  mark's `changed_at` on the one row its episode keeps, so the open state before it is
  stored nowhere. While the edge is live, the follow leg, a source observation and a write
  whose writer reads the replacer raise no part on the target, so its marks stay where the
  close left them. A write whose writer cannot read the replacer opens them as a new
  episode, and the links leg, which writes for no one, closes that one `replaced` when its
  cycle next reaches the edge, as it closes every open mark of a target a live edge names,
  those the replacer's own write left open included (`link_pass`). A read that reopened
  the closed mark would serve a state neither world holds, and every count of open marks
  would have to judge each closed mark's replacer for its reader.
  `knowledge.outline`, `knowledge.citations.check`
  and a proposal's document source read the address as `knowledge.get` serves it: the
  outline through `source_claims.served_document`, the other two through
  `source_claims.served_document_heads`, which reads every address at once and judges each
  head on the label columns it selects, as `served_document` does, with no read of a label
  set by its id. An outline holds the sections of the served document's chunks under the
  name it is stored under, and a check compares the text stored there. The outline notes no
  row on the run's record, so its reply records every set its label scopes admit
  (`run_reads`), its other rows' among them. A reply that notes a row records the sets of
  the noted rows alone, so the citation check notes each document row it serves with its
  label columns, the head it resolves and the row it compares, beside the reply's own rows
  (`read_receipts.note_served_rows_aside`, `request_work.Served.aside`), and so does a
  proposal's document source with each head it finds: the record takes their sets and
  namespaces whichever rows the reply notes and in whatever order, as when memory.get notes
  a draft's memory citation or memory.get_by_id a correction plan's target, and a reply
  that notes no row of its own, as the structured check and `memory.proposals`, still
  records every set its label scopes admit. A head the request is not served there answers
  as an address that holds nothing and counts, as in `knowledge.get`, the statements such
  an address counts.
- **Document writes.** A document write's prior and compare read the head under the name
  the write lands in, under the claim: that head also carries the document's sticky
  columns, original, marks and reusable chunks, which a write under the other name does
  not inherit. A head there the caller is not served is written
  over as none: the write settles, is judged, inherits and answers as over no document.
  A scope that cannot tell the heads its caller reads from those it does not hides heads
  the caller reads: the org's removals went unread or are more than
  `label_removals_max`, the gate check that holds a lapsed entry could not verify, the
  derived shadow's label sets went unread, or a set that carries items was left out
  unchecked (`summary_unread`, `removals_unverified`, `shadows_unread`,
  `items_unchecked`). Every document write and delete is then refused on the scope alone,
  before it reads a row and whatever its address holds (`writes.write_scope`, through
  `namespace_labels.short_scope`; `knowledge.upsert`, `knowledge.add`,
  `knowledge.bulk_add`, `knowledge.delete`, `knowledge.bulk_delete`, the code drafter):
  503 `label_state_unavailable`, `retryable` as raised before the op ran, and past
  `label_removals_max` `LabelSetsPastBound`, refused again until the org holds fewer
  removals or an operator raises the setting past them. Otherwise a write,
  `knowledge.delete` or `knowledge.bulk_delete` would remove a document its caller reads,
  past that document's protection, and a bulk delete would answer it as missing. A
  scope that reads the shadow short instead, more label sets than one read loads
  (`capped`, `SETS_READ_MAX`) or more sets that carry items, or item rows, than one check
  takes (`items_past_bound`, `SHADOW_IDS_BOUND_MAX`, `LABEL_ITEM_ROWS_LOADED_MAX`), is
  narrowed to the op's addresses (`writes.judge_addresses`): one decision read of the
  shadow's live heads there, whatever their label, and their sets judged as a citation
  judges them (`namespace_labels.judged_at`), by their ids where the loaded copy lacks
  them, their items checked alone. That scope answers the request's later reads of the
  target, so a head there the caller reads is decided as served, and one it does not as at
  an address that holds nothing. The reads of sets by id are private work, and a head the
  caller does not read answers as a missing one, but for what a citation names
  (`namespace_labels.citing`): a read by id of its set that fails, or a gate check of a
  namespace its set names, or of whom the caller reads as, that cannot verify, refuses
  `LabelStateUnavailable`; where the caller holds its set's entries and the set carries
  items, their load counts toward the bounds; and the build over its set repeats reads,
  such as the incarnation reads, that a missing head leaves unread. The op is refused only
  when those sets could not be read, `retryable`, or themselves carry more sets that carry
  items or item rows than one check takes (`LabelSetsPastBound`: the same write is refused
  again, and no setting raises the bounds, so it is not `retryable`, carries no
  `retry_after_s` and is classed `configuration`, which no SDK resends; fewer addresses in
  one call carry fewer). A document stored at a judged address since, under a set the
  judgement neither read nor hid and the scope neither reads nor judges by its entries,
  refuses the op, `retryable`, rather than be removed (`write_labels.unjudged`). The code
  drafter judges each address before it asks a model for it (`code_drafts.judge_address`)
  and at its write, each in a block of that address alone (`code_drafts.one_address`), and
  a tree passes over a module whose own sets pass the bounds
  (`labels_past_bound_skipped`).
  Under the claim, a head it read that names a person is read whole again as private work
  (`source_claims.heads_under_claim`), and the head is removed unserved before the row is
  stored, as private work with the read of the address after it
  (`writes._head_after_removing_unserved`). The write's secret screen reads no person's
  decision on a held value of that head either, and the write carries none of its held
  rows through a placeholder its text keeps: each held row carries the label set and
  removals of the document version it describes, and the write reads only the rows the
  label scope it decides over the head with admits
  ([held values](../features/knowledge.md#held-values)). A write judged a draft decides its draft
  first and writes it last (`writes._draft_under_claim`): only a draft it answers stored
  removes such a live head, the same way, before the draft is written, since a draft of a
  new address over a live document reads outdated to every reader and no publish could
  land it. A draft refused (a drafts limit, a conflict with the author's own draft)
  removes nothing, and a removal refused (a hold placed since the claim, a head moved, an
  unfinished erasure) writes no draft. A draft insert that fails after the removal leaves
  the document removed, and the retry stores the draft as over a deleted head. The
  document under the other name stays, since a draft stores no row beside it. While an
  unfinished erasure holds back a document write of the target, a draft over no head its
  caller is served, under a label scope that may leave out the target's documents, is
  refused before anything is decided, whether the address holds a hidden document or
  nothing (`writes._refuse_draft_held`): the removal would be refused only where a hidden
  document stands, and a draft at an address that holds nothing writes no document row
  for the erasure check to meet. A draft over a head its caller is served reads no hold.
  Over a head its caller is not served, removed or deleted before, the draft is decided as
  at an address that holds nothing (`drafts.DraftBatch.store`'s `unserved`): only the
  author's own drafts there are judged, so the write stores none of another author's
  outdated (the removed document's delete outdates them, as private work), and its publish
  dry run reads that document's parse record and open marks as any address's are read and
  plans over neither, so it reads no anchor row for them and keeps none of its marks open.
  The draft records what its author's write decided about the address: the version of the
  deleted row the write left under the draft's name, the removal's tombstone or the row
  deleted before (`DraftRow.unserved_version`), and the version of the live document under
  the other name, one its author is not served, that the write would have removed with its
  row (`DraftRow.beside_version`); 0 for none in both. A document there that the author is
  served is not recorded, and the publish leaves it live beside its row: the write's read
  before its claim refuses a draft over such a document 403, so only one stored there
  since that read is left so. A retry of the author's open draft stores nothing and keeps
  the record of the version it repeats, whatever the address holds now, so it sends the
  same statements as a retry at an address that holds nothing. The publish
  (`knowledge.draft_decide`) runs with no label scope and decides over the address from
  that record, not from its publisher's reads, so whoever publishes it does alike
  (`writes._publish_under_claim`). A deleted row there no newer than the recorded one,
  that row or an older version an erasure of a later writer left as the newest, is decided
  over as none: the published row takes none of its label or sticky columns, that
  document's lineage ends first (`writes._hidden_lineage_ended`), and its held rows go as
  private work once the row is in. A newer row there, such as a tombstone written since
  the draft, or since the version a retry kept its record from, is decided over as stored:
  the published row numbers past it and takes its sticky columns, and for a draft that
  records a computed label none of the tombstone's label, as the author's direct write
  over it stores none ([storing a labelled write](#storing-a-labelled-write)).
  The recorded version under the other name, which stays while the draft waits, goes
  before the row, unannounced, while it is still the live one there, and a hold covering
  it refuses the publish 422 `row_key_held`; a version written there since the draft
  stays. Every publish reads the target's holds before its claim and again under it,
  whatever the address holds, as a labelled write does, so holds that cannot be read
  refuse every publish 503 HOLDS_UNREADABLE alike. The read of the other name's row that a
  record adds runs as private work apart from the request (`labels.unserved_apart`), so
  the publish counts the statements, fills the memos, notes and logs with the request id
  what the same publish at an address that holds nothing does. A draft that records
  neither is published over the address as stored. The published row's revision, like that
  of any write over such a head, still numbers past the hidden head's, and its answer and
  every later read of the document (`knowledge.get`, list rows, a guarded write's
  conflict) show that number: the tables beside a document tell its revisions apart by
  number at its address, so a document numbered from 1 again would share numbers with the
  one it replaced. A turn map is stored and read by address and revision
  (`loom.discussion_turns`), so the new document would read the old one's map at a
  revision it stored none for; a stored-open draft an outdating missed reads outdated only
  while no revision there takes its base again (`drafts.effective_state`); held rows are
  deleted by address, value and revision when a write takes them back; and a stewardship
  review compares its `target_revision` with the head's. Numbering from 1 again would need
  each of those keyed by the document's identity too, or every revision a caller sends or
  is served translated. A live document under the other name that the caller is not
  served, and that is no kept version, goes so too, before the row, unless the write is
  kept: under the claim, which covers both names, a write that is not kept reads the other
  name's address whatever either name holds (`writes._claim_rows`). A write that cannot
  remove such a document stores no row: a row stored above a hidden document that stays
  would leave its open marks and live edges at the address, served to the new document's
  readers, and a row beside the other name's would leave the address two current
  documents. A removal is not undone, though: a write over hidden documents under both
  names whose second removal is refused (a hold placed since, holds the store cannot read,
  a head moved there), or whose row then fails to store, leaves the first removed.
- **Legal holds.** A hold on the hidden document's address or source tags refuses the
  write with 422 `row_key_held`. So does a hold on a source tag the write drops from a head
  under the name it lands in that the caller is not served, live or deleted, and a hidden
  kept version at the address: one answer for every version at the address the caller does
  not read and the write may not land on or remove, so the answer never says which, nor
  names a hold. A hold on a document under the other name that the caller is served
  refuses a write that would remove it 423, worded as a delete of it is refused
  (`legal_holds.assert_not_held`), so to a namespace admin it names the holds
  (`hold_ids`); its own reads of the holds and the document's head run only over such a
  document. Every `knowledge.add`, every `knowledge.upsert` over the wire, and each
  `knowledge.bulk_add` entry written alone, reads the target's holds before it claims the
  address, once per request and whatever the address holds (`writes._target_holds`; an
  upsert reads them beside the address's documents, a bulk call before any write). A
  write that reaches its commit reads them again under the claim
  (`writes._holds_under_claim`), whatever the address holds; one that settles before its
  claim (`unchanged`, a guarded `conflict`) and a rebuild read them once. Before the claim
  the write checks a live head under the name it lands in that
  the caller is not served against them, before it is judged against a kept version
  (`labels.refuse_over_other_side`), and, for a write that lands in the shadow where the
  caller is served no live document, a live target document that it is not served there
  too: only the shadow stores a kept version, and over a hidden one every write is
  refused, one that settles or is held as a draft included, so over such a held document
  it is refused alike. Any other live document under the other name, one beside a head the
  caller is served, a shadow document under a write that lands in the target, or one the
  caller is served, is checked once the write is past the steps that answer or refuse it
  over what it sends and the documents its caller is served (`unchanged`, a guarded
  `conflict`, a draft, an original that is no base64, the store's row check, a required
  suite, the org's documents limit) and its chunking, and before it stores the original's
  bytes or embeds (`writes._other_name_held`), so a hold there refuses no write that
  leaves the document as it is, and a write those refuse answers as with no hold: a kept
  version under the other name refuses no write (`Pair.others` leaves it out), so there a
  refusal says a hold wherever it comes, and coming last it costs the caller a write that
  is stored unless storing its original or embedding it fails. Before the claim and again
  under it, a held source tag the write drops from a head under the name it lands in that
  the caller is not served, live or deleted; and each removal decides from the holds read
  under the claim, all of them before any is removed, as does a document under the other
  name that the caller is served, which goes once the row is published: a hold there in
  the holds read under the claim refuses the write 423 before the row and removes nothing,
  and with no hold the write retires it once published, as the claim's read found it,
  whatever the read before the claim found: one read decides both. A served document
  stored there between the two reads is judged by its rules only then
  (`writes._supersede_other_name`), after the row, and one they refuse stays beside it.
  Under a hold, the retry of a write that removed one document and was refused at the
  second is refused before its claim, so the first stays removed while the hold stands.
  Each check takes the held set and the document's own source tags, with no read of either
  name's heads, so no statement for holds depends on a document the caller is not served
  or on the tags the write carries. A hidden document still changes the write's time and
  where it is refused: under the claim a label set that a head at the address carries and
  that the request's loader did not read is read by its id (`labels.with_capped_kept`),
  uncounted in the request, so it adds only time; and a refusal over a held hidden deleted
  head comes from `prepare_text`, after the head, verdict and link reads, one over a held
  hidden document under the other name that `writes._other_name_held` checks after the
  reads of the suite, limit and key checks too, where one over a held live head under the
  name the write lands in, or over a held hidden target document under a write that lands
  in the shadow with no served head there, comes before them. Holds that cannot be read
  refuse every such write 503 `HOLDS_UNREADABLE`, worded as the write's own hold check
  words it, and so does a target with more active holds than the build takes
  (`MAX_ACTIVE_HOLDS`, [legal holds](legal-holds.md#fail-closed)). A head that moved since
  the claim's read, or one ClickHouse does not hold, answers 409 as the write's commit
  would; a write that sends `expected_revision` answers a `conflict` for such a head under
  the name it lands in, and 409 for one under the other name, where a conflict would name
  a head that did not move. A hidden document an erasure took meanwhile is gone with its
  marks and edges, and the write lands above its tombstone. After each removal the write
  reads the address again under that document's name, as private work: a hidden document
  under either name whose erasure has run under the Postgres authority but not yet in
  ClickHouse, which its name still reads live, refuses the write 409 before any further
  removal, as a head moved under that name, so the write lands neither above nor beside a
  document under erasure and ends nothing it left. An unfinished erasure that holds the
  removal of a hidden document back refuses the write 503, worded as the write's own store
  words that refusal (`erasure_hold.write_refused`), as at an address with no such
  document, though there the write sends its chunk and side rows before the store's check
  refuses its row, and here it stops at the removal, before them. A document removed under
  the other name keeps what its delete leaves (its `derived_from` edges, live for a
  restore) under its own name, which the write's row, stored and read under the other
  name, never reads, so no end runs for it. A head stored there since the write read the
  address is judged under the claim
  as that read judges a head (`labels.over_other_side`), and one it refuses is never
  removed or written over in passing: a person's kept version
  the caller is not served, a shared version under a kept write, and the caller's own kept
  version under a write that is not kept while the caller is served a newer version under
  the other name. A write of the text the head holds, which applies its links to that
  head, judges it so too. The write is refused 409, and its retry's read of the address
  refuses it (422 `row_key_held` or `kept_beside_shared`). Once the write is decided, just
  before the store, what the deleted document then at the address left there, the removed
  head or one deleted before, ends, so the row takes none of its edges or marks
  (`document_effects.end_left_behind`): its `derived_from` edges, which a delete leaves
  live for a restore, and what a delete whose effects did not land or are still to publish
  leaves (open drafts, which it outdates as that delete would, anchors, parse record, open
  marks, `replaces` and `rests_on` edges). The end runs as private work apart from the
  request (`labels.unserved_apart`): the request's counted work, spans and metrics leave
  its statements out, it fills copies of the request's memos, its notes reach no
  `degraded`, and what it logs is logged once it ends, from no request. A failure of the
  end refuses the write. A write that then stores nothing, its end failed or its store
  known not to have landed with its head unmoved, writes those `derived_from` edges back
  live, as private work too, holding the claim until they are back
  (`EndedLineage.take_back`), so a restore of that document observes them again. Under
  the ClickHouse authority a document insert that may have landed, one a cancel cut
  included, counts as not landed once the read that settles it finds no row at its version
  on any server it asks ([concurrent edits](../features/knowledge.md#concurrent-edits)). A
  store that may have landed leaves them ended: under the ClickHouse authority one that
  read finds, one the read failed for, and one whose verdict could not come within the
  claim; under the Postgres authority a commit whose answer was lost; and a row in that is
  still to publish or whose older chunks were not retired. So does a store a moved head
  refused, since another version then holds the address. The write places none of that
  document's held rows again: a placeholder of its
  text that the new text keeps is read as at an address that holds none, and stays with no
  row (`screening.held_rows`' `carried`). Once the row is in, that document's held rows
  are retired as private work but those of the values the write's own screen held, whose
  rows the write replaced (`screening.retire_unserved`), as a write over a served document
  retires the rows its text drops in its counted work; a store that fails otherwise
  retires none, and they stay until that document's purge. The end stores that document's
  parse record as one no later parse carries on from (`document_parses.left_behind`), so
  whatever anchors the new document reads it as none: the write's effects, a retry that
  applies its links, and the reconcile of a row still to publish once it is published. So
  do a `marks.confirm` and a `knowledge.move` before that reconcile: the confirm keys the
  text as at an empty address, and the move carries no code state from the record. None
  carries its section keys or reads an anchor row or edge because of it, and the record
  each writes goes past that one's version. A write whose store is known not to have
  landed, its head unmoved, puts the record back as one its document's next parse carries
  on from, with the `derived_from` edges (`EndedLineage.take_back`). The end stores that
  record last and on its own, once the rest of what it writes is in, so an end that fails
  before it leaves the record as it was: live when its delete's effects did not land,
  which the reconcile then runs. After a store that may have landed, or an insert of that
  record the end sent and saw fail, the record stays so. It keeps the instant its delete
  tombstoned it at, so a restore of that document within the revive window, a day inside
  the tombstone purge's horizon, finds what that delete left and revives the record at
  the restored version (`anchoring.revive`). Past that window, or when that revive fails,
  the restored document's parse and its owner's next write over the deleted document both
  read the record as none and key every section anew. The count of the chunks the write
  supersedes is read as at any address and answered as none. So, for a write that stores
  its row, the statements the request counts are those of a write at an address that
  holds nothing. In an org that may hold a labelled row, the `Server-Timing` of every
  `knowledge.add`, `knowledge.upsert` and `knowledge.bulk_add` carries no store part,
  decided by the org alone (`request_work.withhold_store_parts_in`): the bytes their
  reads read follow the documents at the address, read before any refusal. Their ledger
  rows carry none of the statement figures either; an operator finds those statements in
  `system.query_log` by the request id. `cost.summary` still counts the compute of their
  counted statements, which it joins by request id (`insights.store.usage_measures`), so
  that compute still follows those documents.
- **Batch writes.** When the caller cannot read a head in the target, the batch path of
  `knowledge.bulk_add` treats that head as a single write does. The batch checks the
  visibility of the initial heads together and checks again under the claims
  (`writes._seen_all`). An entry's conflict, `unchanged` under `replace`, refusal and
  inherited columns name no such head. The batch needs no `labels.over_other_side` check
  under its claims. It writes plain entries into the target alone, which holds no kept
  version, since a kept label stores apart.
  A batch call whose label scope leaves out rows of the target
  (`LabelScope.leaves_out`), or whose target may hold a tombstone a labelled write left
  (`documents.judges_deleted_heads`), so that a head there may be hidden from its caller,
  reads the target's holds before its checks (`writes._target_holds`, once per request
  with the entries written alone) and again under its claims (`writes._holds_under_claim`),
  one statement each whatever its entries are over; any other call reads no hold for its
  batch, as a write that keeps its source tags reads none. From them,
  before the review and again under the claims, an entry over a live head it is not served
  that a hold covers, or one that drops a held source tag of such a head, live or deleted,
  is refused 422 `row_key_held` in its own outcome, worded as the single write's refusal,
  and stores nothing; the other entries go on. The hold check over the heads the caller is
  served counts every entry of the batch in its wording, so neither a refused entry nor a
  hidden head changes a word of it. Under its claims the batch decides the entries judged
  drafts, each as at an address that holds nothing when its head is one it is not served,
  as under a single write, and a call whose scope may leave out the target's documents and
  that holds a draft over no head it is served is refused first while an unfinished
  erasure holds a document write of the target back (`writes._refuse_draft_held`). It then
  removes every other such live head it stores over or holds a stored draft over at once,
  in one commit of their tombstones, reads those addresses again, and writes the drafts
  after it, none over a head that stays; each row lands above what its address then holds,
  its revision numbered past it, so the entry answers that revision. The removal and the
  read after it run as private work apart from the request, as a single write's do
  (`writes._over_unserved`, `labels.unserved_apart`), and so does the claims' whole-row
  read of a head the call is not served that names a person
  (`source_claims.heads_under_claim`'s `unserved`). The confirm reads the Postgres
  authority sends for a head in its state run as private work inside the request, as in
  every read by address (`documents._confirm`, and the read again of `document_heads`).
  So for an entry that stores its row, the call counts the statements a call at addresses
  that hold nothing counts, and notes, fills memos and logs with the request id what such
  a call does. The title of the rolling-upgrade rule on a `knowledge.bulk_add` entry over
  a hidden head names those reads as an exception; a request counts none of them, as the
  rule on reads by address states ([rolling upgrades](rolling-upgrades.md)). A refusal of
  that commit that one head can cause, which wrote nothing, has each head removed alone,
  and an entry over one that stays stores nothing and answers as a single write whose
  removal is refused (`writes._head_stayed`): 422 `row_key_held` for a hold placed since,
  its own 409 for a head moved since the claims' read or one ClickHouse does not hold, or
  the `conflict` naming the head as the caller is served it for an entry that sends
  `expected_revision`. A head whose erasure has run under the Postgres authority but not
  yet in ClickHouse, which the batch's read after the removal still finds live, stays so
  too, answered as a head moved since. A head that stays so refuses no other entry. Holds
  the store cannot read (503 `HOLDS_UNREADABLE`) and an unfinished erasure that may reach
  the namespace (503 worded as the write's own store words it, as under a single write)
  refuse the whole call, since no removal there could pass: met at that commit, they
  refuse it with no row, draft or tombstone stored; met while each head is removed alone,
  they refuse it with no row or draft stored, and the heads removed alone before stay
  removed, as after a single write that removed them. Right before the store, what each
  deleted document then at an entry's address left there, a head the batch removed or one
  deleted before, ends as under a single write, every such document's in one wave
  (`writes._hidden_lineage_ended`); each such document's parse record is stored as one no
  later parse carries on from, as under a single write, and rows known not to have landed
  write those `derived_from` edges and parse records back, except at an address whose head
  moved, whose version holds it. A failure of that end refuses the whole call. An entry
  over such a document places none of its held rows again when its text keeps their
  placeholders (`screening.held_rows`' `carried`), and once the rows are in, each such
  document's held rows go but those of the values the entry's own screen held, a row of a
  placeholder its text only kept included, in one statement for all such documents, as
  private work apart from the request (`screening.retire_unserved`), as under a single
  write; a released or purged row stays. A source worker's batch decides over each head
  as read, its conflicts too. The batch's secret screen and its carry read the held rows
  under the call's label scope, as a single write's do, and a source worker's batch reads
  every one ([held values](../features/knowledge.md#held-values)).
- **Revise.** `memory.update_by_id` of a shadow row reads its write configuration on the
  target and judges it against the peers the request reads under the target, never a
  shadow row it may not read. A text that the target's version holds is answered as any
  other text is when the caller is not served that version, and so is a correction's
  (**Another text**; [required suites](regression-suites.md#every-write-of-a-memory-row)).
- **Promote.** `memory.promote` refuses a labelled source row with 422
  `LABELLED_COPY_REFUSED`, as a move to a team does: `loom.shared` carries no label column,
  so the copy would reach readers the label excludes.

## Kept versions and sharing

A kept version is a version whose label holds a kept entry. It is its person's own version
of a key, a record key, a block or a document address, and it sits beside the version
every other reader reads, the shared one, which no kept write tombstones, supersedes or
rewrites. The pair splits a key's versions into the kept side and the rest by the label,
never by `user_id`, so a shared row stored under the person's own `user_id` stays shared.
`LabelScope.kept` holds, for each shadow, every loaded label set whose entries hold a kept
entry, whether the request reads it or not, so a writer whose scope does not admit a
person's kept entry (a service token writing under that person's identity, or a request
sent with `include_per_item: false`) still finds the kept version on the kept side. The
kept sets, and the ids of every set loaded (`ShadowSets.ids`, `LabelScope.loaded`), are
found once when a shadow's sets are loaded (`ShadowSets.kept`), and each request's scope
reads them from that copy.

A shadow past `SETS_READ_MAX` sets is loaded only in part (`LabelScope.capped`), a shadow
whose sets could not be read is loaded not at all, nor is any shadow of a request with no
caller (a worker, auth off), and a copy loaded before a set was stored lacks it: on
another replica than the writer's, until the label set watermark moves
(`acl_watermark_poll_seconds`) or the copy's TTL passes. Each can miss a kept set.
`labels.with_capped_kept` closes that gap before any pair is split: it reads the entries
of the heads' set ids the shadow's loaded sets lack, in one primary-key statement
(`namespace_labels.sets_by_id`) in the org its caller names, since a working-memory or
document head carries no org and a scope whose sets went unread names none, and adds each
kept one to the pair's scope. Inside a request the read runs uncounted in it
(`ch.uncounted_in_request`), in no `ch` or `pg` part of `Server-Timing` or the request's
ledger row, since a head the caller is not served may carry such a set. A failed read, or
a call that names no org, refuses the call 503 `label_state_unavailable`
(`retry_after_s` 5) with nothing changed: a version no read proved unkept is neither
removed in passing nor refused as kept. A head whose set the loaded copy holds takes no
statement, and a call over many keys (`key_pairs`, `served_by`: `memory.import`'s key
heads, the documents a source claims) reads all their heads' unknown sets in one
statement. A Postgres working-memory transaction, where no statement may run, judges a set
it does not know by the entries its head row carries (`labels.held_kept`), the entries the
set was made from. So `on_kept_side`, which reads the set id, answers as
`label_scope.holds_kept` over the row's own entries does, the one predicate copy, snapshot
and person checks use. `key_pair`, `key_pairs`, `record_pair`, `document_pair`,
`served_by` and the working-memory block pairs all go through one of these two, and a unit
test fails any function under `server/` that calls `pair_of` without either.

- **Serve.** A request whose person is the kept version's person is served the newer of
  that version and the shared one, under any per-item mode but `none`; a read sent with
  `include_per_item: false` is served the shared version and names nothing of the kept
  one. Every other reader is served the shared version. A kept version of a
  writer identity is served to that writer identity alone. A kept version stored under
  the identity of the shared one is a revision of that memory and keeps its `memory_id`,
  so `memory.get_by_id` serves each reader the version of the id it is served, as
  `memory.get` does by key. `memory.list`, its count and `memory.keys` name such a key
  once: for a request that reads a kept set, a readable one, one read on the reader's own
  rows alone or a requested version's (`label_scope.kept_read`), a key with a live
  version of one keeps the version `memory.get` serves among its live versions under each
  identity, before any filter, and the other is left out (`ORDER BY` the served order,
  `LIMIT 1, 1 BY` the identity and key). Every other key's rows are listed as they are,
  so the pick reads only the keys of the person's kept versions; in a shadow whose sets
  were read short, it reads every key the shadow holds.
  `memory.search` ranks each stored version by its own text, so a person whose kept
  version and the shared one both match a query can get a hit for each: picking one would
  take a keyed read of every hit's versions on each search. At a past time, a reader who
  does not read the kept set reads the key's other versions alone: the kept version is
  left out of its versions, its bounds, the keys a list or a search names and the changes
  `memory.changes` lists. A kept version stored as a key's head under its name is no
  head either: on ClickHouse that name's head is taken from its history, its newest
  version the reader does not leave out. Under the Postgres authority the reads check
  heads read under the whole condition, where such a kept head is hidden, so that name
  adds nothing to the key for such a reader. A document read at a past time, by time or
  by revision, and the ingestions a search at a past time judges its hits by, find a
  document's newest ingestion without another person's kept revision. Both planes leave
  each such version or revision out, save one whose set the scope's copy of the sets lacks
  where no subquery reads the sets ([reading labelled rows](#reading-labelled-rows)).
  `namespace.worklist` lists each stored version that waits, so it can list both too, and
  every read beside its ranking keys an item by the name its row is stored in
  (`Listed.namespace`): its trust fields (`decision_trust.trust_by_row` reads one call,
  plus one for each further stored row of an id), its kind state (the head of its
  whole identity under that name, `reads.kind_state_heads`), its served reads (the ledger's
  reads of the copies of its key stored under that name, `served.by_key_sql` with `by_name`)
  and its changed evidence (the curator's citing rows by id, name and key). A mined decision
  whose document is gone while a person keeps it (`decision_sources.kept_edges`) is found at
  its edge's key, which is the namespace's (`curator_citing.stale_citing`), so a labelled
  one stored in the shadow, listed under the shadow's name, matches no such finding and is
  not listed under `evidence_changed`. `served_total` sums the reads of the rows of the
  namespace and its shadow the caller may read (`served.read_sum`), so a row under a removal
  the caller lacks adds nothing; a sum not read within its two seconds answers null, named
  in `degraded`. A caller who may read every row of the namespace and none of the shadow
  (`LabelScope.plain`) is summed from the ledger alone, with no read of the rows, so the
  reads of rows since erased or purged count too; any other caller's sum matches each read
  to a stored row.
- **Write.** `Pair.others` never returns a kept-side version. A kept write tombstones
  nothing; a write served the shared version supersedes the other shared versions as
  above and leaves the kept version live and unchanged.
- **Delete.** `memory.delete` and `knowledge.delete` served a kept version remove that
  version alone, and the shared one stays for every other reader. A memory's kept version
  deleted while a version of its key stays live takes only its own vectors and chunks:
  the key's procedure run ledger, its record and the summaries built from it rest on the
  shared version and stay as they are. Served the shared version, or none, they leave the
  kept version live.
- **Restore.** `knowledge.restore` leaves out a kept version its caller is not served
  (`label_scope.holds_kept` over the row's entries) before it judges the address, so a
  person's live kept version does not keep any other reader from undoing a delete of the
  shared document: the shared one is restored under the other name beside it, and the answer
  is the one the address gives with no kept version. A caller served the kept version is
  answered `live` with it, and nothing is restored, even when the shared document that
  caller deleted was newer: with the shared document deleted, that caller is served its kept
  version, as `knowledge.get` serves it, so the address is live for it. A reader not on the
  kept side still restores the shared document.
- **Cite.** A proposal or a correction item for the whole namespace may cite a shared
  document a person keeps a version of. `citations.first_unshared` reads the live row
  under both names whatever the request's scope admits, and refuses with 422
  `citation_not_shared` a document of one user under the namespace that the scope
  admits, or one under the shadow that is the head the writer is served (the newer of
  the two the scope admits, a tie to the namespace). A one-user head the writer does not
  read, under the namespace hidden by a removal or under the shadow by its label, and one
  under the shadow it is not served, a person's kept version beside the shared document,
  answer as no document: the citation is checked against the shared document when the
  writer is served one, and at an address that serves the writer nothing else a
  proposal's citation is stored as missed (`citations.cite`) while a correction item's is
  refused with 422 `citation_unchecked` (`correction_plan._references`).
- **One row key.** A table's row key holds one version, so a kept version beside a shared
  one needs another row key. A `memory.set` settled kept over a version of another user is
  filed under its person's `user_id` and reads the key there. A keyed write whose row would
  land under the same row key on a version it does not revise, a kept row over the shared
  version, or any row over a kept version other than the request's own, is refused 422
  `kept_beside_shared` with nothing stored: `memory.set`, `knowledge.upsert`,
  `working_memory.set` and the copies alike. A person's own kept version takes their kept
  revision and their labelled one, which drops its kept entry. A knowledge document is one
  row at its address whatever its user, so a kept revision over a labelled shared document
  under the shadow is refused with a message that names another `source_uri` instead of
  another `user_id`. When the request is not served the version its row would land on,
  another person's kept version or a shared version its scope does not admit, the refusal
  is 422 `row_key_held` and names nothing of that version: not its content, its label,
  whose it is or that it is kept. It still tells the caller that the row key holds a
  version it does not read, as the residuals of a write or delete over a hidden row do
  ([one current version per key](#one-current-version-per-key)). A caller reaches it
  only by writing under that version's identity (for a kept version, its person's own
  `user_id`) or at a document's address, which is one row whatever its user.
  `memory.update` and `memory.update_by_id` reach it too, through a revision that
  `memory.set` stores in the shadow ([revisions](#revisions)), which writes under its
  row's own identity and key. Storing the row would remove a version this design never
  removes in passing, and answering as stored without storing would lose the write
  unannounced, so the refusal is the narrowest answer left.
- **Compare-and-set.** A person who reads both versions may name either one's hash in
  `memory.set`'s `if_match_sha256`, whichever is served. A kept write filed under its
  person's `user_id` is compared against the version it was served under the `user_id` the
  request named, and under Postgres its commit is held to that version too, or, served
  none there, to that key having no live version, so a write to it in between, or a
  version created there, sends the call back. It holds the write locks of both keys from
  its read to its insert, the named one's first: one settled kept while it reads the key
  runs again holding the person's key's lock too. Naming the kept one revises it, and the
  revision stays kept unless `labelled` is sent. Naming the shared one revises the shared
  one, so the row keeps that version's items, whichever `user_id` it is filed under: a
  write the person's reads attribute becomes their newer kept version, and the shared one
  stays current for everyone else; an unattributed write becomes the key's current version
  for every reader, and the earlier kept version stays the person's, unchanged.
- **Answer.** A kept memory's `withheld` names the shared version of its key it left as
  it was, `shared_unchanged` with its `memory_id` and `key`: the version the write was
  served, or, for a write filed under its person, the version under the `user_id` the
  request named. A kept document or block answers it null.

`memory.update_by_id`, `memory.update` and `memory.amend` settle what per-item reads
attribute to a revision for the outcome its row holds, in place, and refuse one that would
change it ([revisions](#revisions)): a revision of a kept row stays kept and a revision of
a shared row stays shared. `memory.record.write`, `decision.record`, `decision.outcome`
and `decision.review` compute no per-item outcome, and refuse the caller's text per-item
reads attribute ([typed records](#typed-records), [decisions and user
corrections](#decisions-and-user-corrections)).

A person shares a kept row with `memory.update_by_id` and `per_item_outcome: labelled`
(`server.memory.app.share`); `per_item_outcome` there takes `auto`, the default, which
leaves the row's label as it is, or `labelled`, and refuses `kept` as a value the op does
not act on. A share stores the row as it is, its `char_limit` included unless the call
sends one. Its checks run in order, and each refusal names no item and stores nothing, as
does a refusal by a check every revision runs at the write (a lock on the value, an
expired row, a stale `if_match_sha256`): the label set of the shared row is stored right
before the row, once every check has passed (`update._land_revision`):

1. The call changes nothing the row says: a `value`, `tags`, `concepts`, `entities`,
   `relations` or `entity_types` sent, empty or not, is refused 422 `VALIDATION_FAILED`
   with `reason: share_changes` and the field, since the shared row carries the kept
   row's items, which name no read new content came from, and an empty field replaces
   the row's own (`tags: []` clears its tags). A field sent as null keeps the row's.
   Revise the row, then share it.
2. The request is served the row, as a read of its key serves it, and the row is kept for
   the person the request reads as; for any other caller, a caller under a `none`
   ceiling, and a row kept for a writer identity, the call answers as for a missing row
   (`updated: false`). A row shared already is resent only by a caller served it. A row
   with neither a kept entry nor an item holds nothing to share, so the call answers the
   same and stores no revision, as it does when a kept version's id serves a newer
   shared version of its key.
3. The caller writes the row's target: 403 `AUTH_INSUFFICIENT` with reason
   `writer_required` otherwise, including a writer grant revoked after the row was kept.
   This is the one org-wide id refusal that is not answered as for a missing row: only
   the row's own person, who is served the row by its id, is told, so it confirms nothing
   the caller does not hold. A row kept in a personal collection is refused 403
   `personal_collection` whatever the caller's grants, without write access too: its
   target is that collection, so sharing it would be a move, which only a disclosure
   makes.
4. Its items are within `write_label_max_items`: 422 `per_item_label_over_limit` with
   `cause: share_width` and a `next_step` pointing to a disclosure otherwise.
5. Its label carries no person entry other than its kept entry (`user:<P>` or
   `user:<P>/<bot>` from a read made for one person): 422 `audience_person_entry`
   otherwise, since no share, disclosure or publication request removes such an entry.
6. No version it replaces under the other name is one a person pinned or verified: 423
   `LOCKED`, as `memory.set` over such a version answers (`protection_gate.refuse_early`).
7. The row is no decision's or other kind's row (`labels.is_kind_row`): a kept row lies in
   the shadow, where a revision of one is refused 422 `label_too_wide`, cause `record`,
   naming no namespace ([typed records](#typed-records)), so its label view offers no
   Share.
8. No pinned row of another identity holds its key and scope with another text among the
   rows its shared label is judged beside, the target's and its new set's: 409
   `PINNED_CONFLICT`, or 423 for an agent's pinned row beside a person's, since its text is
   new to the readers the share adds (`pin_guard.refuse_beside_pin`, [reading labelled
   rows](#reading-labelled-rows)). The new set's rows are read where the request reads that
   set, and, where no check of its scope judged the set, when the share found every item
   admitting the caller and the caller holds every entry of the set. Where the request's
   label sets could not be read and its scope does not read the new set, or the gate could
   not answer for an entry of that set, the share is refused 503 `label_state_unavailable`
   instead.

The shared row is the kept row's next version, with the same items and namespace entries
and without the kept entry: its label set is stored before it, and it is served to every
reader of the target whom each item's list admits. The kept row's links to the turns its
capture stored beside it in the shadow are retired before the shared row is written and
again once it is in, as for any revision that drops a kept entry ([outcomes](#outcomes)),
so those readers are not served the turns read under the kept label. It becomes the key's
one current version under its identity, so the versions under the other name are
superseded (one the caller is not served as private work), and readers the lists do not
admit read no version of the key there. The answer counts those readers in
`withheld_from_readers`, only for a caller every item's list admits, or answers `withheld`
with the labelled message when they cannot be counted. The shared version is stored before
the other name's versions are retired, so a share cut off between the two leaves both
live; the same share sent again finds the row shared already (items and no kept entry),
runs the protection check, retires what the other name still holds, and writes the row
again under its own label.

A share sent with `dry_run: true` runs the same checks, refused as the share would be,
stores no label set and no row, and answers `updated: false`, `dry_run: true` and the
count the share would answer: `withheld_from_readers`, or `withheld` when the readers
cannot be counted. A row the call would answer as missing answers `dry_run: false`. The
dashboard's Share states that count before its confirm. A build before the share's dry run
refuses it 422 as a dry run without a disclosure, so nothing is stored there either.

A share replaces no version under another `user_id`. A kept row whose write named `-` is
filed under its person's `user_id`, so after a share the version under `-` stays as it
was for that identity's readers. It carries none of the kept row's items, so nothing the
items' lists refuse reaches a reader through it. Retiring it would remove a version of an
identity that neither the share nor the kept write revised, and would leave that identity
with no version for any reader, the ones the lists admit included, since the shared row
stays under the person's `user_id`. Sharing the row as that identity's version would need
the row to record the `user_id` its write named, which no column holds.

A build before `label_scope.KEPT_SIDES_MIGRATION`, a migration with no statement, serves
a person the newest version they are admitted to and removes a kept version under the
other name when it writes or deletes the shared one; its working-memory read serves a
block's newest row, a tombstone included. So a write that per-item reads attribute waits
for every live build to run that migration, a fourth mark `labels.per_item_ready` reads,
and no kept version beside a shared one is stored while such a build serves. A write
this build serves that no item read attributes leaves live a kept version an older build
stored; that build's next write or delete of the shared version removes it, as its own
first write would have. `loom doctor --rollback-to` refuses a rollback below the migration
while a live kept version stands beside a live row of its target under the same row key,
and under the Postgres memory authority while any label set holds a kept entry
(`rollback_kept_sides`).

## Working memory

`working_memory.set`, `working_memory.append` and `working_memory.replace` take every
label field except `derived_from`, and compute the block's label once, before the block's
lease (`labels.label_for_write`). Its label set is stored once the write passes the
`person_entry_user` refusal (below) and the rollout gate
([rolling upgrades](#rolling-upgrades)); a refusal after that, of the label's width, of
an `append` or `replace` past the block's limit, or of a missing block or substring,
leaves the set stored with no row. A block whose label names a namespace is stored in
the target's shadow, so a hook's note written after a restricted read reaches only
readers of that read, `context.pack` included. A block has one head across the two names,
but a person's kept block, which stands in the shadow beside the shared one
([kept versions and sharing](#kept-versions-and-sharing)):

- **Read.** A get reads the block's newest row under each name (`_block_rows`, the pair
  read that does not take the label condition) and serves the newest live one the
  request's scope admits. A tombstone retires the row of its own name alone, as a Postgres
  delete removes it, so a person whose kept block is deleted reads the shared one again,
  and a block with no live row the scope admits reads as missing. A render and the
  scratchpad reads keep, per block, the newest live row the condition admits (`LIMIT 1 BY`
  after `FINAL`, `DISTINCT ON` under Postgres) before their limit. Each block an answer
  carries is noted with its label columns, so a run that reads a labelled block carries
  its label into its record, and no reply names the shadow. A get and a render note the
  blocks they answer. `context.pack` notes the blocks its section keeps: not a block whose
  key a narrower layer holds, another project's bookmark or a block past the section's
  cut. The run scratchpad of `memory.search` and `memory.ask` likewise leaves out a
  session block whose key a run block holds, and a block past its cut.
- **Write.** Under the block's lease a write reads both rows and builds on the served head
  alone. `set` stores its own label; `append` and `replace` keep the head's text, so they
  store the head's label with theirs (`labels.union`), refused 422 `label_too_wide` where
  the union names more namespaces than `write_label_max_namespaces` and than the head
  (`labels.held_to_width`), as a revision of a memory is; a label set that union makes is
  stored before the row. The row lands under the name its label selects, and once it is
  stored a live row under the other name is tombstoned at the row's version in a second
  insert, and one the caller is not served in an insert of its own, as private work, under
  the block's lease; a reader admitted to one name alone then reads the block as missing.
  A kept row tombstones nothing, and no row tombstones a kept one (`Pair.others`), so a
  person's kept block and the shared one each stay as the other is written. The row goes
  first because ClickHouse commits each partition of an insert on its own: a send that
  fails between them leaves two live rows, the newer served, and never a block with
  neither. A hidden head is tombstoned, never merged: a writer who cannot read it starts
  from the head it is served. Unlike a memory key's, the row's version is drawn above
  every row of the block under both names, a hidden one included: the tombstone that
  retires a row under the other name carries the new row's version, so it must outrank
  that row under `FINAL`. A version is a write time, so after a hidden row from a clock
  running ahead the answer's version follows that row's and names nothing it holds.
- **Delete.** `working_memory.delete` served a person's kept block tombstones that one
  alone, and the shared block stays for every other reader. Any other delete tombstones
  every live row of the block but a kept one, which stays its person's; with no head
  served it still removes a hidden one, as private work, and answers `deleted: false`, as
  for a missing block. A delete that would remove no row, of a block whose only live row
  is a kept one the caller is not served, answers as for a missing block and writes
  nothing.
- **Postgres.** A write locks the block's row under the target first, so writes under
  either name queue on one row (a placeholder for a missing block), then stores the row
  under its name and deletes the other name's row in the same transaction, but a row the
  decision spares (`Decided.spared`): a person's kept row, and the shared one beside a
  kept row. A row under the shadow the caller is not served, beside a write stored under
  the target, is deleted after that commit and before the answer, in a transaction of its
  own as private work, while it is still at the version read. A delete removes the rows a
  ClickHouse delete would tombstone and spares the rest; with no head served it commits
  nothing of its own and deletes them so. A label set the union makes commits with the
  row. The heads carry their entries, so a person is served their kept block. The boot
  copy from ClickHouse carries the label columns, and leaves out a shadow's blocks while
  an erasure of its namespace is unfinished, as it does the namespace's. A block's key is
  checked against the index bound under the name it is stored under, so a labelled write
  of a key that fits only under the namespace is refused 422.

A label that holds a person's entry makes the block that person's, as for a memory write,
so a user erasure of the person removes it. A block is read by its exact identity, so the
write must name as its `user_id` the person's login handle as the directory spells it
(`labels.person_user`), the user a user erasure under that handle matches: any other
`user_id`, `-`, an address and the handle in another case included, is refused 422
`person_entry_user`, whose message names the handle, before anything is stored. A memory
write sent with `user_id` `-` is stored under the person instead; a block stored that way
would be missing to its writer's next read, and an `append` resent after that read would
add a second copy to the person's block.

## Declassify

`governance.declassify` removes namespaces from the labels of selected rows of one target:
by `items` (`memory`, `working_memory` or `document`, each by its id: a memory id, the
hash of a block's key, a document's address hash, so an id never names a row's content),
by the `run` that wrote them (`''` for the rows written in no run), or by a `filter`
(tags, `source_class`, writer, run, a time range, and `lapsed` for rows carrying a
removal entry that lapsed). It rewrites the three tables a labelled write stores rows in:
`memory`, `working_memory` and `documents`. A record's versions in `memory_records` carry
the label of its writer's memory row (every version a write or `loom reconcile` publishes
under the Postgres authority, where a close and a restamp keep the label of the version
they copy, and a close of a head that stores none takes its writer's row's at the close
([every rewrite carries them](#every-rewrite-carries-them)); under the ClickHouse
authority that row's removals, on every record a write stores at a key), and the
declassification rewrites the row alone. The record stays hidden in `memory.record.query`
and `memory.record.history`, never served sooner than its row: each version there is
judged by the label it carries. Under the Postgres authority the declassification rewrites
`memory_current`, so a read of the record's head, which judges the head by that row,
serves the record. A later write publishes a new version the row's label serves, while
the earlier versions stay out (a head that stores none closes with the row's label, so
that close is served too), and a `loom reconcile` over its key, or the record relabel
while its walk has not passed the head, sends its head again with the row's label, which
serves that version. The other labelled tables keep the label columns of the head they
are built from, so no selection finds a labelled row there
(`server/memory/store/declassify.py`,
`NOT_REWRITTEN`). A row whose label carries [per-item entries](#per-item-entries) is
never selected: a narrowed label holds entries alone, so it would serve the row to
readers its items refuse. A `filter` whose `tags` name a people tag of a decision
(`decision:owner:<key>`, `decision:maker:<key>`) selects no memory whose sensitivity is
`high`, on the dry run and on the confirm alike and under either memory authority, and its
answer leaves the statements counted and the bytes read out of its `Server-Timing`: a
selection answers a count and titles, with none of a `high` decision's people
([filtering decisions](decision-lineage.md#filtering-decisions)). `items` select such a
memory.

Every call is first a dry run (`dry_run` defaults to true). It answers the count, the
title of each row the caller's own label scope admits (at most 50), a document's as a read
of the document answers it ([field classes](sharing.md#field-classes)), the other rows
grouped by how many of their label namespaces the caller does not read, the namespaces
dropped, and `preview_sha256`. The hash covers the target, the selector, the entries
dropped and each selected row's table, key and version, never counts or titles. A confirm
sends the hash back; a selection that changed since is refused 409 `PRECONDITION_FAILED`,
reason `preview_changed`. A selection past `declassify_rows_max` rows (100 by default) is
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
retired, so the key keeps one current version. A memory row that stays keeps its vectors
and chunks, relabelled; one that moves is queued for embedding, as a copy is. A
declassification discloses a memory row, never the turns a capture stored beside it in the
shadow: before the row's new version is stored, and again once it is in, its links in the
shadow to turns stored there are tombstoned (`apart_turns.retire_links`). Those turns were
read under the label being narrowed, and `memory.evidence`, the deep pass and source
passages judge a turn by the label of the memory version whose link they follow, which
would be the row's new version, or a later version of its id stored in the shadow again
under another label, such as a write that reads another namespace revising the row once it
moved. A link to a turn of the target stays, and a person erasure still finds the turns
through the retired links. A retirement that fails stops the confirm with the row
unwritten; a row whose write is then refused because its head moved keeps no link to those
turns. The second retirement runs once the write is sent, whatever the insert answered and
the steps after it did, and one that fails, or follows an insert not confirmed in, is
recorded for the projection repair, as [outcomes](#outcomes) describes. A row whose key
holds a newer live version under the target, left live in the shadow by a supersede that
failed, is superseded and not rewritten, and its links are retired first, a failure
refusing the confirm. A disclosure of a labelled row, rewritten by the same writer,
retires them too, and so does any row stored in the shadow that drops a kept entry of a
version it is written over there, a share and a kept row's copy into the shadow included
([outcomes](#outcomes), [kept versions and sharing](#kept-versions-and-sharing)), and a
writer that puts a stored version back
([snapshots, restores and transfers](#snapshots-restores-and-transfers)). A capture that
links the row, or the repair of its failed link, reads the row again once its links are in
and retires them when the row no longer stands for the version it linked, or when its key
holds a newer live version under the target, so a link written while the confirm rewrites
the row does not outlive it ([outcomes](#outcomes)). A document that
stays is stored again with its chunks relabelled, and the links, facet values and
derivation record it owns are written again under its new label; one that moves goes as
`knowledge.move` moves it, and a document a source sync owns refuses. The confirm lowers
each dropped removal entry's `est_rows` by the rows rewritten that carried it, and never
clears one: the label upkeep worker's count does. A rewritten row keeps its writer as its
actor, and the audit row and the journal record name who declassified it. The actor names
who wrote the content, so the writer of a memory row left in the shadow keeps its access
to revise or delete it (`label_scope.OWN_ACTOR_COLUMNS`), the declassifier gains none to
content it did not write, and the selection's writer filter and a listed row's `writer` go
on naming who wrote it. It is not atomic across rows: a row that fails stops the confirm
and leaves the rows before it declassified, and a row that changed after the confirm's
selection was read, or a document another write holds at that moment, is left as it was,
so `declassified` counts fewer rows than `count` and the next dry run shows it. A decision's
or another kind's memory row whose new label still names a namespace is rewritten in the
shadow as any row is, its text unchanged, as a touch, a verify, an unpin and an item
re-point write such a row's versions there ([typed records](#typed-records)): the confirm's
answer never depends on the type of a row its caller may not read. Once the drop empties its
label it moves to the target, beside its record. A row counts as rewritten once its new
version is stored. A memory row's version under the other name that fails to retire is
logged and left, and the confirm goes on: reads resolve the two names by the version served.
A later confirm that selects such a version, older than the key's live one under the other
name, retires it as the write over it would have and counts it as not rewritten, a
decision's or another kind's included. A moved memory row whose embedding fails to queue
stops the confirm, counted as rewritten; a document the move refuses for any reason but
another write holding it stops the confirm with nothing of it changed. A failed relabel of a
row's vectors or chunks, or of the rows a document owns, is logged and leaves them under the
old label, which serves fewer readers. The confirm writes one `governance.declassified`
audit row (the id of each row it wrote, by kind, a digest of the selector, counts, never a
title) and a widening governance journal record for the rows it wrote (counts alone: the
ids, up to `declassify_rows_max`, are more than a journal record holds), also when a later
row failed, each counting those rows, and only then lowers the estimates, a failure of which
is logged. A journal record that fails leaves the rows rewritten, logged and counted as any
widening record written after its change is, so the confirm still answers what it wrote, or
the refusal that stopped it. A reader of the target is named the namespaces the audit row
holds in `dropped` only where it reads them, with the others counted in `dropped_hidden`
([reading the trail](../features/observability/audit.md#reading-the-trail)). The selection
and the reviewed confirm's read of the audit log decide what a confirm does, so they read
with the decision settings and sequential consistency. The lists decide nothing and read
with the default settings, but their reads of the label sets and of what waits for review
(the `labelled_output` kind, the `namespaces` view's `pending` and the backlog) read with
sequential consistency, as a read after the caller's own confirm does. The selection's
condition on the label columns prunes nothing by the tables' sort keys, so it reads every
live row of the target and its shadow, and the rows and bytes it reads grow with rows of
label sets it neither lists nor counts. A declassification therefore holds the request's
store figures back before its first statement where the org may hold a labelled row
(`request_work.withhold_store_parts_in`): its `Server-Timing` carries no `ch` or `pg` part
and its ledger row no statement figures. In an org with no label set and no removal entry it
keeps them.

With `reviewed` and a `run` (`''` for the writes made in no run), the call marks the
target's Declared complete writes of that run reviewed as they are, which rewrites
nothing; the target's admins and its declassify-role holders may. Its hash covers each
write's time, its memory id or document source, and the document revision it stored. It
marks at most 10,000 writes since the run's last review, the oldest first, whatever
`declassify_rows_max` says, and leaves out the writes of the time where that bound falls,
since a review marks through a time; the run's item stays until another review marks the
rest. An op's audit row is an unawaited insert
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
| `disclosures`       | the same                              | the disclosures published to it, each item named only to a viewer every item's list admits ([disclosure](#disclosure))                                  |

A title is served only for a row the caller's own label scope admits, and a row's id never
names its content; a label namespace or a cited item is named only when the caller reads
it, and the rest are counted. A memory row, listed, cited or a declared write's, is judged
with its writer, which a listed row (`Selected.writer`) and a head (`Head.writer`) carry:
one the caller wrote under a set it reads on its own rows alone (`LabelScope.own_only`, or
a set that carries items under per-item `own`) is titled and named, and another writer's
row of that set is counted or left untitled, as a row the caller does not read; no version
an open publication request lets in is titled or named. A listed row, in a declassify's
dry run too, or a declared write's, of a shadow whose label sets were not read whole is
judged by its entries, as the cited items' condition judges it. A document's title, a
listed row's, a cited item's or a declared write's, is answered as a read of the document
answers it, so each value it holds under a [field class](sharing.md#field-classes) hidden
from the request reads `masked`. A
document whose address a read leaves out (a copy of an assigned source whose connection
nobody verified within the bound, or a native source's document while its withhold
applies: `copy_freshness`) is listed, in a dry run too, as a row the caller does not read,
and a cited one is counted. A Declared complete row names the namespaces of its label
whose declassify role the caller holds, which its Declassify drops. Removal lapsed lists a
row for an entry that lapsed in the row's own target: one entry can lapse in one target,
where the default label was narrowed, and still hold in another. The audit log is read by
namespace, from at most 90 days back: one target, a page's targets, or the review targets
the `namespaces` view lists. The `namespaces` view runs a fixed number of statements
whatever it lists. Each view holds the request's store figures back before its first
statement where the org may hold a labelled row (`request_work.withhold_store_parts_in`):
the label sets that name a namespace are read across the org's shadows before those of the
targets the caller does not read are dropped, and a page or a count of waiting runs reads
every row of each shadow it names, those of label sets it neither lists nor counts among
them. The `namespaces` view's `pending` counts what each role reviews: a label namespace's
runs of labelled rows, a target's runs of Declared complete writes. A row's cited items are
those its last `memory.set` or `knowledge.upsert` sent and its audit row keeps: a write
whose label carries per-item items keeps no document, so such a row lists and counts none
of the documents it cited, only the memory keys. They are read from the page's
oldest version, then, for the rows whose write that read did not find, from when what they
hold was first written (a memory's key, a document's revision), so a later version of the
row, such as a declassify, keeps them; a row last written by either op more than 90 days
ago shows none.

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
them the kind answers `capped` and its count is a floor. Those reads hold the request's
store figures back first, as the `namespaces` view's do. Each `label_upkeep` pass first
counts the items of every org, whoever reviews them, and the age of the oldest
(`loom.governance.labelled_awaiting_review`, `..._oldest_s`), in at most half of the
pass's time, so the recount of the removal summary always has the rest. It leaves out an
org that is suspended, being deleted or deleted, whose items nobody can clear, and counts
nothing while the cell's gate is shut. The gauges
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
`memory.bulk_get`, `knowledge.get`) answers its `label`: the label namespaces, whether the
label holds a person's entry, and the lapsed removals whose namespace the reader reads,
each with why; a read that takes `fields` keeps the `label` its answer carries, whether or
not they name it.

## Disclosure

A disclosure publishes a kept or labelled row, or a new write, to every reader of the
namespace it is written to, past what its items' lists admit
(`server/memory/app/disclosure.py`). It is a person's decision, made in the dashboard: a
memory's **Publish to `<namespace>`…** in its drawer sends `memory.update_by_id` with
`disclosure: {target}`, and `memory.set` takes the same field for a new write. The two
ops' MCP schemas leave out `disclosure` and `preview_sha256`, and the `dry_run` of
`memory.update_by_id`; an MCP call that sends `disclosure` or `preview_sha256` is refused
`OP_NOT_ON_MCP`. `memory.pin`, which takes `memory.set`'s input, refuses both fields.
`decision.record` takes no disclosure: a decision's row carries no per-item label to
publish.

`memory.update_by_id` publishes the row as it is: a change to the row sent beside
`disclosure` is refused 422 (`field` names it), so its preview names the row's own items
alone; edit the row in its own call, before or after. Its `dry_run` previews a disclosure
or a share (`per_item_outcome: labelled`, [kept versions and sharing](#kept-versions-and-sharing)),
and is refused 422 without either; `preview_sha256` is refused without a disclosure.

The call with `dry_run: true` is the preview, and so is one that sends neither `dry_run`
nor `preview_sha256`; a build before disclosure stores that second form as a write
(below), so a client sends the preview with `dry_run: true`, as the dashboard does. The
preview stores nothing and answers `disclosure_preview`: every item the row's item set
carries (or the label the write would carry), named as `derived_from` names them;
`target_readers`, the people who read the target (`readers.people_reading`);
`newly_reading`, how many of them some item's list leaves out
(`item_check.check_for_readers`); and `preview_sha256`. A target whose readers cannot all
be named answers both counts `null` with `readers_over` (5,000) and runs no check. The
hash covers the op, the row and its version, the sorted item ids, the target and its
sorted readers, or `*` for readers not named, so a confirm sees a target that came back
under the bound. The confirm is the same call with that `preview_sha256` and every item
the preview named in `disclose_items`.

The target is bound before any check, from where the row is written: a new write's own
namespace; a labelled row's own target (`naming.target_of`), rewritten in place; a kept
row's own target for its person when the row lies in a target's shadow; and, on a kept
row, the target of an open publication request naming the caller that the call names
(Publication requests, below), the one choice a call makes. A row kept in its person's
personal collection has no target of its own. A
disclosure that names another target is refused 422 with `field: disclosure.target`. The
row of `memory.update_by_id` is the one the caller reads (`namespace_for_id` with viewer,
then the caller's label scope), so a kept row of another person is answered as a missing
row. Both steps then refuse, in this order, each with nothing stored:

| Refusal                                                                                                                 | Answer                                            |
| ----------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- |
| The row carries a person entry an audience read put there                                                               | 422 `audience_person_entry`                       |
| The row or the write carries no item                                                                                    | 422 `VALIDATION_FAILED`, `field: disclosure`      |
| A live process lacks a per-item mark (`labels.per_item_ready`)                                                          | 503 `OVERLOADED`, `rollout_incomplete`            |
| Not a person's own dashboard session (a CLI login, a personal agent, a bot, a delegated call)                           | 403 `AUTH_INSUFFICIENT`, `disclosure_not_allowed` |
| Without the declassify role on each item's collection, a place on every item's list, or a source that allows disclosure | 403, the same reason                              |
| Without writer on the target                                                                                            | 403, the same reason                              |
| The hash moved since the preview (confirm only)                                                                         | 409 `PRECONDITION_FAILED`, `preview_changed`      |
| The confirm omits an item the preview named (confirm only)                                                              | 422 `disclosure_incomplete`, with how many        |

The declassify role is the one of the collection the item's mirror mirrors, never the
target's (`disclosure.may_disclose`, the one rights check). A right of that check, or
writer on the target, that cannot be read refuses as one not held, and marks the answer
as the server's. A source's `disclosure` control, set by a namespace admin with
`knowledge.source.update` on a mirrored source, the only kind whose items carry lists, is
`declassify_role` (the default) or `off`, which no holder overrides. No refusal names an
item. The preview runs the checks too, so it counts a target's readers only for a caller
who could confirm. A labelled row's disclosure, its preview included, and the preview of a
person's disclosure of their kept row to its own target, while `memory.set` is served that
row (`disclose_row._confirm_serves_row`), are then judged as the row they would store,
without its items or its kept entry, beside the pinned rows of its key
(`disclose_row._refuse_beside_pin`): another identity's pin of another text among the
rows that label is judged beside refuses it 409 `PINNED_CONFLICT` before anything is
written, as for any text new to the readers it reaches ([reading labelled
rows](#reading-labelled-rows)), and a kept row's pin is judged as `memory.set` judges
the copy over it. Where the request's label sets could not be read and its scope does not
read the set that label names, or the gate could not answer for an entry of that set, it
is refused 503 `label_state_unavailable`, with nothing stored. A kept row's confirm meets
that guard on `memory.set`'s path, over the version it is served. At a holder's confirm of
another person's kept row, and at a person's confirm to a target other than the row's own,
`memory.set` is served another version of the key, or none, never the kept row; so is the
person's confirm to its own target once a newer version of the key in another row of the
same identity is served to them. Their previews are not judged beside pins, and can pass
where the confirm is refused. An earlier disclosure's copy of the row carries the kept
row's id above it, so a later disclosure by that id reads the copy wherever the person is
served it, and the copy is no kept row.

The confirm then writes:

- a labelled row: rewritten in place through the declassify writer
  (`declassify.drop_items`), its namespace entries and removals kept, its item set
  dropped; once the label names nothing, it moves from the shadow to the target, and the
  target's webhooks are sent `memory.revised` when the key's version there is live or is
  the deletion the row's revision left unannounced, else `memory.written`. A decision's or
  another kind's row whose label, without its item set, still names a namespace would
  stay in the shadow, and is refused at the preview and the confirm, as a kept row's copy
  is (below); the rewrite leaves one that became such a row since the read, and the
  confirm is refused 409 `preview_changed`;
- a kept row: a copy into the target over `memory.set`'s path with neither its items nor
  its kept entry, read by every reader of the target; the kept row stays as it was. A kept
  row whose label also names namespaces is copied into the target's shadow under its own
  name, where the copy is its next version and would read the row's links, so memory.set
  retires the row's links to the turns stored beside it around the copy's write, as for
  any row that drops a kept entry ([outcomes](#outcomes)). A copy into the target reads no
  link of the shadow, and a copy into the shadow refused before memory.set stores its
  label state stores nothing, so the kept row keeps its evidence. A copy refused after
  that step has retired them already, as failing closed takes, and the kept row loses that
  evidence: contention past the admission deadline, the write fence, a Postgres commit
  refusal, or under Postgres a verdict gone stale at the commit whose next round merges
  the copy into a row that states the value, answered 409 `already_stated`. A decision's
  or another kind's row whose copy would be stored there is refused 422 `label_too_wide`
  with `cause: record`, naming the label's namespaces; the row is not copied and no
  disclosure is recorded, since its typed record is stored in the namespace ([typed
  records](#typed-records)). Once the checks above pass, the preview and the confirm
  refuse the row they read, before the confirm stores anything; the copy's write judges
  again the version of the key it is served, so a confirm over a kept version that moved
  since the read is refused there, leaving the item set its record would have named stored
  and named by nothing. The copy declares the row's class where that is `external`,
  `imported` or `derived`, and `imported` for a row that stores none, so text its
  publisher did not state stays marked. The copy of an `extracted` or `observed` row
  carries a trace prefix that implies the class and names nothing; any other copy carries
  no trace, since its new readers may not be served what a trace names. The copy of a
  profile built under agent `-` keeps its trace in the row's own target: `memory.redact`
  of a memory there finds the profiles built from it by the ids the trace names. It finds
  no copy in another target or in the target's shadow. A copy that merges into a row of
  the target that states the value already stores nothing, and the confirm is refused 409
  `already_stated`, with nothing recorded. A value whose text the read did not carry
  cannot be copied as it is: once the checks above pass, the preview and the confirm
  refuse it 422;
- a new write: stored in the target with neither the items nor a kept entry. A write that
  merges into a row the target already states stores nothing, and its confirm is refused
  409 `already_stated` as a copy's is. A write sent with `proposed` is refused 422
  (`field: proposed`) before anything is read: no reader is served a proposal until an
  admin accepts it. A write the target's review rule would hold as a proposal is refused
  403 `review_required` before its row is stored. The write's own `memory.set` receipt
  keeps none of the `derived_from` references sent, which can name an item or a row the
  target's readers are not served.

A write's disclosure (`memory.set`, and the copy of a kept row) is decided once, before
the write takes a lock, over the items of the write's own label and of the version of its
key it is served. The write then settles its label over the version it revises as any
write does and stores it without the items or a kept entry (`disclosure.settled`); a
version that brought another item since refuses the confirm 409 `preview_changed`. Such a
write retires no kept row of its key: a keyed write leaves every kept-side version as it was
(`Pair.others`).

A confirm first stores a copy of its items under a random id that no item key derives
(`labels.record_opaque_item_set`), then publishes the row. It then writes one
`memory.disclosed` audit row in the target (the person, when their dashboard session
began, the target, the row written and the row it came from, the item count and the
copy's id, as decimal text in `item_set`) and one widening record in the governance
journal (`memory.disclose`, the same without the person), and counts `disclosed` in
`loom.write.derived_from_mirror`. The audit row carries the label of the published row
alone, none for a row stored in the target, never that of the row it came from: every
reader of the published row reads it (`audit.list`), a viewer of the target whom an item's
list leaves out too. So neither row names an item or holds anything derived from one that a
guessed document could be checked against: not the item ids, not the id of the items' own
set (a digest of their keys), not the preview hash. An erasure of an item's document or
mirror reaches the copy as it reaches every item set. A record that is not stored cannot
take the publication back: the confirm still answers the published row and names the
missing record in `degraded`, a dropped audit row is counted with every dropped audit row
(`audit_writes_dropped` in `/v1/health`), and a refused journal record as a governed
write's widening record is (`widening_after_write`). Labelled outputs → Disclosures
(`governance.labelled_list {view: "disclosures"}`) lists them to the target's admins and
declassify-role holders, reading each row's items through the copy: each item by id and
title only to a viewer every item's list admits while the set is whole, else the items'
sources by name, each with a count, and under '' the items whose source cannot be named
(erased, no longer served, or from a source no longer registered). A page whose items'
sources cannot be read lists a whole set's items untitled and counts every other row's
under '', and says so in `degraded` (`disclosure_sources_unread`). A page stops before the
row that would take its items past 4,096, the most one disclosure names, so it reads a
bounded number of items' lists, documents and sources.

A read that serves a memory row carrying an item set answers three facts on its `label`
(`labels.view_of`, `disclosure.row_facts`), each from facts the request reads once, never
a statement per row: a page of rows (`memory.list`, `memory.bulk_get`) first reads the
item sets of all its rows and what a disclosure reads of all their items together
(`disclosure.prime_row_facts`). The facts are `can_disclose`, for a person's dashboard
session that writes the row's target and may disclose its items; `disclosure_target`, the
target it was computed for, set exactly when `can_disclose` is; and `can_share`, for the
person of a kept row of their own in a target's shadow who writes the target, while its
items are within `write_label_max_items`. A row carrying an audience person entry offers
neither, and so does a row whose target's writer check cannot be read, which is still
served whole; the writer check marks nothing there. A decision's or another kind's row the
disclosure would store apart offers no `can_disclose`, since its disclosure is refused
([disclosure](#disclosure)), and no `can_request_publication`; a decision's or another
kind's row offers no `can_share` either, since a share revises it in its shadow, which is
refused ([typed records](#typed-records)). A kept row that offers neither Share nor
Request publication shows no kept line and no publication request in the drawer, one an
earlier build opened included. The drawer offers Publish from `can_disclose`, never from
`whoami.declassifies`, which keys on the label namespaces a per-item label does not carry.

### Publication requests

Looking up the namespace of a memory by id checks labels without serving any
source item (`id_namespace.checking_id`). The row and item limits of the caller
still apply. The read that serves the row accounts for its items. Checking
whether a caller has a row to publish also serves no documents. A request on
a kept row and a disclosure of its source items mark their answers
`mirrored`. A lookup that finds no subject for the call adds no such mark.

The person of a kept row who cannot publish it asks the people who could
(`server/memory/app/publish_requests.py`). The fourth fact, `can_request_publication`, is
set on the person's own kept row when `can_disclose` is not, and the drawer offers
**Request publication…** from it. `can_share` is computed against the row's own target
alone, so a personal collection's row named in its person's request to a target offers no
share to that target. A kept write whose `withheld` offers `publish_in_dashboard` also
offers `request_publication`, with the same link to Memories, when someone could publish
the row's items to its own target; a row kept in a personal collection is not offered it.
The route is decided before the row's label is, so the request then checks the label's
other namespace entries too and can still be refused 409 `no_publisher`. The dashboard
sends `memory.publish_request {memory_id, target}`, which MCP does not list, and only the
person's own call opens a request: a bot acting for them, or an agent's token, is refused
403 before anything is read (`reviewers.own_call`). The holders are the people who could
complete the disclosure: the declassify role on every item's collection, writer on the
target, a place on every item's list and on every other namespace entry of the row's label,
with every item's source allowing disclosure (`publish_requests.holders_for`). They are
read from the grants (`readers.people_holding`, `readers.holding`), so an org admin who
holds no grant on a collection is not named. A destination with no eligible publisher
refuses a new request and its preview with 409 `no_publisher`. The author can still
preview a previous request to that destination. Its current `holders` list is empty.
A `dry_run` stores nothing and answers the holders and the open or last request to the
target. Only a dry run may leave `target` out, which answers the last
request to any target and, while it is open, who could publish the row to its target now,
as the drawer reads it for a row kept in a personal collection, which has no target of its
own. A row any other caller sends is answered `found: false`, as a missing row is, a row
carrying an audience person entry is refused `audience_person_entry`, and a kept
decision's or another kind's row whose copy would be stored apart is refused 422
`label_too_wide` with `cause: record`, its dry run too, since no holder could publish it
(`disclosure.kind_disclosure_refusal`), in words that say no request was opened
(`publish_requests.KIND_ROW_REQUEST_TEXT`). A request opens only once every live replica
runs migration 493 (`machines.require_fleet`); until then the call is refused 503
`rollout_incomplete`, after its dry run is answered. One request is open per row and target:
its id derives from the row, the target, the version and the row's last request there, so
two calls that read the same last request store one request, which Postgres inserts once and
ClickHouse keeps once under its sort key, and a request asked again after it closed is a new
one. ClickHouse stores an open request at the lowest version and each close at its insert
time, so the second of those calls, landing after a holder declined or published the
request, never opens it again. A call on the version an open request names, when the people
who could publish it are no longer those the request names, withdraws it and opens a new one
naming them, so no request is left naming only people who cannot act on it; the drawer
offers **Request publication…** then. A call that finds the row's open request on another
version than the row's, which a path that closes none leaves open (a rollback that brings
back another version, a withdrawal that failed), answers it as withdrawn, so the drawer
offers **Request publication…** again. Only a call that opens the next request, past every
refusal, closes it as `withdrawn` first: a dry run stores nothing, and until then a holder's
Requests list or worklist closes it (below), so its holders stop counting it.

A request names one version of the row: `loom.publication_requests` (Postgres under its
authority) holds the shadow, the memory id, the label set, the content hash, the target,
the person, the holders and the state, `open`, `declined`, `published`, `withdrawn` or
`gone`. While it is open, each holder reads that version alone: `LabelScope.requested`
carries its (memory id, label set, content hash) triple, which a read under `admitted` of
the live heads, `loom.memory`, renders as one more term of the shadow
(`label_scope.REQUESTED_TABLES`); a ClickHouse read of heads by id (`reads.live_heads`),
which resolves each key's head before it tests it, selects the head's content hash while
the scope holds a requested row. The triple is bound as
`Array(Tuple(UUID, UInt64, FixedString(64)))` in ClickHouse and as
`unnest(uuid[], bigint[], text[])` in Postgres. No other version of the row, no older
version a rollback brings back under the same label set with other content, no other row
of its label set, no history read, no search and no read that leaves per-item rows out
serves it. A read that reports on a namespace's rows or reads beside a code answer
(`namespace.validate`'s checks, a finding's evidence, a code answer's lessons, the memory
heads a hit's code links and the out-of-date marks are read from,
`code_links.served_heads` and `heads_by_identity`) reads no requested version either
(`label_scope.without_requested`), nor does a search: the scope its legs read under
(`retrieval.label.labelled`), the usage counters of its hits and a parked page's label test
(`guidance._label_denied`) hold none. The worklist's stale verifications and duplicates, and
`memory.dedup_list`, report on the namespace's rows too, and list no requested version, and
`memory.dedup_resolve` settles none; nor do the worklist's reads beside its ranking (its
served reads, kind states and trust fields): a requested version its review kinds list
counts none of its reads and is left out of the kind-state and trust reads, so it carries no
kind state and no trust field, and adds no degraded note. `memory.inspect`,
`memory.lineage`, the curator's and the mentor's reads, a namespace's summary, taxonomy and
tuning reads, `memory.ask`'s lookups and `memory.aggregate` read no requested version
either, nor does a read that picks rows to delete, to check a write against, or to cite as
evidence. The triples are read once per request (`namespace_labels.requested_rows`), and
each open request is checked again against the holder's grants, lists and sources before it
admits anyone (`publish_requests.still_holds`), so a holder who loses one of them stops
reading the row while the request stays open. A caller named in no request issues no
statement for them: the org's open requests by holder are one value of the grant cache
(`grant_cache.PUBLICATION_REQUESTS`), which opening or closing a request drops in its
process and moves the watermark of for every other, with no grant map dropped and no policy
moved. `memory.get_by_id` and the disclosure read of `memory.update_by_id` find the row by
its id through the request (`namespace_for_id(..., via_request=True)`), then serve it only
when a grant of the caller reaches its namespace or it is the requested version
(`id_namespace.requested_only`); every other op addressed by id, an as-of read among them,
answers the row as missing. Like every op by id, the lookup through the request leaves out a
soft-deleted namespace, whose shadow's requests `namespace.delete` leaves open. A read of
the requests or a check of a holder that fails admits no one, and marks the reply the
server's.

`/v1/whoami` answers `publication_requests`, the open requests naming the caller (at most
100), and leaves `declassifies` as it is, so a holder who is only a writer of the target
starts no labelled output count. The dashboard lists Review queue, offers Labelled outputs
and adds the count to its badge while it is above 0; once Labelled outputs lists the
requests, the badge and the tab count those listed until whoami is read again, so a decline
or a publish, which lists them again, moves both. Labelled outputs → Requests
(`governance.labelled_list {view: "requests"}`) lists every open request naming the caller
that it still passes the check of, at most 100 as whoami counts them, so the view has no
page and takes no `limit`. Each is read as the caller reads the requested version:
**Publish to `<target>`…** opens the disclosure's preview for the request's target, and
Decline (`memory.publish_decline {request_id}`) closes it as `declined` for every holder; a
request not naming the caller is answered `declined: false`, as a missing one is. Only the
holder's own call declines, as only the person's own call requests: an agent's token or a bot
acting for them is refused 403 `person_only` before anything is read. A decline reads its
request before the requests naming the caller, which read as none while their store does not
answer: one whose request cannot be read fails, 503 `POSTGRES_UNAVAILABLE` under the Postgres
authority, and is not answered `declined: false`.

Neither op keeps a stored answer (`replays=False`): each admits only a person's own call,
which its handler alone checks, so a call sent again with its idempotency key is decided
again. A request sent again answers the request its first call opened, with
`requested: false`, while that request is open and names the same holders; once it is closed
or its holders changed the call opens a request, and once the row is gone it answers
`found: false`. A decline sent again answers `declined: false`, as for any closed request. A
`memory.set` or `memory.update_by_id` that names `disclosure` keeps no stored answer either,
a preview or a confirm (`Operation.keeps_answer`): its handler alone checks the person's
dashboard session and their rights over each item and the target, so a call sent again with
its idempotency key is checked again on the row as it is then, and the two ops' other calls
keep their answer. A confirm sent again after it landed runs as the same call sent with no
key does and writes what that call writes.

A disclosure of a kept row is bound to the target of an open request naming the caller that
the call names, else to the row's own target, else to the newest such request's: a holder
who reads the row through requests alone and names another target is answered as for a
missing row, and the requests stay open. The row's person, named as a holder of their own
request, publishes to its target as any holder does, and their drawer offers Publish to it
when they do not write the row's own target. A confirm, once its disclosure is recorded,
closes the row's open requests to that target as `published`; the disclosure's copy, which
reuses the row's id, withdraws its requests to other targets only when it replaced the kept
row, and leaves the requests to its own target for that close. Any other new version of the
row, with other content or another label set, withdraws them once it is stored; a version
that changes neither, such as a pin of the same value, leaves them open, and a new request
to the same target replaces an open one on other content. A tombstone written through
`handlers._write_tombstone_row`, by `memory.delete` (a contraction) or `memory.move` among
others, closes them as `gone`. One written by another path, such as `memory.clear` or a
blacklist sweep, closes none: such a request admits no one, as no live head carries its
version. A close that follows a publication, a revision or a tombstone is logged and left
when it fails, since the request then names a version that is published or is no longer
the row's. Either way the Requests list and the worklist leave out an open request whose
row's live head is not the version it names, and close it, as `withdrawn` when the row has
another version and `gone` when it has none, once a read with sequential consistency
confirms it, so its holders stop counting it: one close for every such request of a list,
a write these read ops make. A request that read finds on its version, which a lagging
replica showed moved on, is listed with the head it read. When that read fails, the list
leaves out every request the plain read showed moved on and says so in `degraded`
(`publication_requests: moved_on_unconfirmed`); a close that fails is logged and left for a
later list. The worklist leaves out a declined request whose row `memory.publish_request`
answers `found: false`, which no new request can settle: the row's live head in its shadow
is not kept for its person, is one that person's label scope leaves out, or is gone; a read
by id answers the live head of its id in the row's target, which is not older; or the row's
namespace is soft-deleted, where an op addressed by an id finds no id. It leaves out, too, a
declined request on a decision's or another kind's row whose disclosure would store it
apart, which `memory.publish_request` refuses: judged on the head it read
(`disclosure.kind_disclosure_refusal`), a row the person's label scope admits. A share
leaves a head that is not kept, and so does a disclosure's copy that replaced the kept row.
The person's own disclosure of a kept row whose label names no namespace keeps the row and
stores its copy in the row's target under its id. A declined request whose row's id is live
in a second namespace its person reaches, as `namespace.restore` leaves it, is listed,
though the op answers `found: false`: the list reads one namespace. The list reads one head
of an id in each name, the newest: where a restore under another agent left an id under two
keys of one name, and the newest of them is a head the person's label scope leaves out, the
op reads on to the older head, which the list does not. Under the Postgres authority a close
updates only a request still open; in ClickHouse it stores a new version of each request it
reads open just before. The person's drawer shows the request's state from one dry run of
the row's own target, with beside it one naming no target, whose request it shows too when
that names another target; a row kept in a personal collection, which has no target of its
own, reads the second alone. The worklist of a request's target lists it as
`publication_requested` to its holders. The worklist of the namespace that keeps the row
lists it, once declined, as `publication_declined` to its person, whichever target it names
(`publish_requests.declined_waiting`). Asking again for the same row and target takes a
declined request off that list: the read keeps the newest request of each row and target
(`publication_requests.declined_for`), so a request to another target leaves it listed. The
cap of `publication_requested` is the cap of the read of every request naming the caller.
`publication_declined` reads at most 200 declined requests of its person, those closed last
across every namespace (`publish_requests.DECLINED_READ_MAX`), and is `capped` when it reads
that many. The 200 include the requests the worklist then leaves out, whose rows' heads it
reads after them: a request closed before those 200 is not read, even when the worklist
lists none of them, and `publication_declined` is `capped`.

## When items leave

An item leaves Loom when its document is deleted from its mirror, when its source or its
mirror is removed, or when an erasure or a privacy removal takes it. `item_check.gone`
reads which items have: an item whose mirror no live registration names, whose document no
longer serves it, or whose source is no longer an active mirrored or observed registration
of the namespace its mirror copies, and the retired marker a label set carries once it loads
short of the items it counts (`namespace_labels.as_counted`). It reads these from the same
facts a check for readers reads (`item_check._facts`). A stale listing, a list that admits
nobody, a source under another credential than a shared one and an observed source are not
an item that left, though a check for readers refuses each: a later sync may admit readers
again, and a read admits the copies of such a source to some readers (their owner, a
worker's readers, the presenters a copy's set names). The read
check needs nothing more: no list admits an item that left, so a row whose label carries
one reads for nobody, the person a kept row is kept for and every reader of its target
included, and a disclosure preview, a share and a publication request of it answer as for
a missing row, naming no item. When the item is shared again with a list that admits them,
the row reads again under that list. A privacy removal's purge of the item's document
retires every item set that held it, so their rows never read again.

The `label_item_upkeep` worker (`server/memory/workers/label_item_upkeep.py`, every five
minutes) walks the label sets that carry items, org by org, in the key order of the store
that keeps them, 1,000 sets a page from the last set checked, a cursor the primary key
prunes on, and checks a page's items together (`items_gone.check_sets`). A page ends
before the set whose items would take it past 20,000, the item rows one request loads, so
one page reads no more of its items' mirrors, sources and documents than a read does; a
page keeps its first set whatever it carries. It stores a set it finds gone in
`loom.label_items_gone`, and the same row with `removed` 1 once each item of the set has a
list again, or, at the end of an org's walk, once the set is no longer live, which it
reads from the first set stored as gone, 10,000 a page (`items_gone.clear_stale`); a set
whose state did not change writes nothing. Nor does a set of a shadow that an erasure
unfinished since the page was read may reach (a namespace erasure of its target, or a
scope that may name it, read from the erasure ledger once for the page when a state
changed): the erasure's `label_state.delete` deletes the shadow's rows, and a write landing
after it would keep them. The table holds ids alone and is ClickHouse under both memory
authorities: the next walk writes it again from the sets. The pass's cursor is the org and
the last set it checked, so a pass cut short, or stopped between pages, goes on from there;
one that runs out of time among the stale sets reads them again from the first. A page
that fails is read once more while the pass has room; an org whose page fails twice is left
for the next walk. The worker checks nothing until every live replica runs migration 498,
which made the table (`machines.fleet_at`; the pass is `idle` with `rollout`): an older
build's namespace erasure has no step for it. The worker decides no read and changes no
row: a row it has not reached is refused already, and one it has listed reads again as
soon as its item does. `loom.labels.items_gone` counts the sets found gone and back, by
`change`.

The worklist lists those rows by id, never by content or item
(`server/memory/app/items_gone.py`):

- `label_item_gone`: one entry per live row of the namespace's shadow under a set found
  gone, the longest gone first. A row kept for the caller is listed to the caller, labelled
  "kept in your own scope"; to an admin of the namespace also each labelled row, with no
  label, each row kept for a writer identity that names no person, and each row kept for a
  person who left, labelled with the person. `ref` and `target_key` are the row's id,
  `state` is `kept` or `labelled`, and `waiting_since` is when the set was found gone. A
  listing reads at most 10,000 gone sets, the longest gone first, and 10,000 rows, those of
  the longest gone sets first, and says it is capped past either. When an admin's read of
  the people who left fails, the rows kept for them are left out, the listing says it is
  capped, and `degraded` names `departed_unread`.
- `kept_person_inactive`: to the namespace's admins, one entry per live row of the
  namespace's shadow kept for a person whose account was deactivated or removed (the
  directory's departed people, matched under every verified spelling of the person), gone
  or not: `ref` and `target_key` are the row's id, `label` the person and `waiting_since`
  when the person left. The person who left first comes first, each person's oldest row
  first, and the person's first entry counts the person's rows in `open_count`. A listing
  reads at most 10,000 rows, those of the people who left first, and says it is capped past
  that.

`memory.delete_unreadable {namespace, memory_id}` deletes one such row by its id through
`memory.delete`'s path (`handlers.delete_unread_row`): a governance removal filed under
the row's identity, a tombstone that keeps the row's label, and no webhook. Unlike
`memory.delete` it refuses no value: the row goes because nobody can read it, not because
its writer took its content back, and a refusal would keep that content out of every later
write of the writer's scope. Its vectors and chunks follow it, and once no version of its
key stays live so do its run ledger, its record and the summaries the caller does not
read. Unlike `memory.delete`, a lock on the row does not refuse it: `memory.unlock` reads
the row by its key, and no caller can read this row, so a lock would keep it forever. The
op writes an audit row that names the row's id, and the tombstone is noted for it, so it
carries the row's label and is served only to the readers the row is (`audit_label`). The
row's person deletes a gone row kept for them, and an admin of the namespace a gone
labelled row, a gone row kept for a writer identity, or any row kept for a person who
left. Whether the row's items are gone is read again, with sequential consistency, before
the delete. Any other caller, a bot's token and any other id are answered
`deleted: false`, as a missing row is. The answer serves no row, so it carries no
`mirrored` mark: the check of which summaries the caller reads marks no mirror read
(`per_item_scope.checking_rows`). A kept row's open publication requests close as `gone`.
MCP does not list the op and the dashboard offers no control, since the row reads for
nobody and no drawer opens it: the assistant's Worklist card lists the entries, and
`loom worklist --namespace <ns> --kind label_item_gone` (or `--kind kept_person_inactive`)
prints under each one the `loom call memory.delete_unreadable` that deletes it.

`labels.repoint_items(org, {retired item: survivor item})` re-points the labels that carry
an item of a source retired in favour of a survivor holding the same documents: each live
label set that carries a retired item is stored again with its items mapped, under its new
id, and each live row of its shadow gets a new version under the new set, every other
column as it was, its vectors and chunks relabelled, so the row reads under the survivor's
lists. A label set first stored by this pass names `worker:items-repoint` as its actor: no
token's actor takes the kind `worker:`, so no principal reads as its writer. A set that
already lost an item for good is left as it is.

## Erasure

A namespace erasure names each namespace's shadow beside it (`saga_steps.erased_scope`),
so every namespace step and census count reaches the shadow's rows. While it is unfinished,
memory intake into the shadow waits for it ([memory consent](memory-consent.md)) as intake
into its target does, so no labelled `loom.memory` write (the refusal policy's intake)
lands in the shadow after the steps swept it: `scopes.may_cover_intake` judges a shadow row
by its target. Knowledge document writes, conversation turns, working-memory blocks and
context offloads into the shadow wait for it the same way, judged by the target through
their own ledger read (`server/erasure/domain/stored_hold.py`).

A content refusal holds under both names of a key. `memory.delete`, a user erasure and a
namespace erasure record a refusal under the name the deleted row is stored in, and every
refusal check reads the refusals of the key's namespace and of its shadow
(`naming.key_names`): a write of `memory.set` or `memory.bulk_set`, a capture's facts and
turns, an evidence import's chunks, and a decision move's copies, stored in either name,
are each refused a text deleted or erased under the other. So are the reads that predict
or mirror that check: a read of the past, a restore's marks of refused values and a change
request's refused values. Both names are bound in the check's one statement, under
ClickHouse and Postgres, so a check sends no more statements than one under a single name.
A ClickHouse write takes a refusal stripe of the namespace scope of each name, and a
Postgres write tries the namespace lock of each, so a deletion or an erasure under either
name holds it back while it records. So a ClickHouse write into `n` waits in `fence.admit`
while a deletion holds the gate of the namespace scope of `n~derived`, a forget of a user
`-` row stored there or an erasure's capture of that scope, and answers 503
`BACKEND_UNAVAILABLE` once it has waited the 60 s write limit; a Postgres write into `n`
fails its try-lock, a retryable 503 `RefusalLocked`, while an erasure page holds the lock
of `n~derived`. A write into `n~derived` waits or fails the same way on a deletion in `n`.
A write refused for a text deleted from a row stored under the other name gets the answer
a write refused under its own name does: 422 `VALIDATION_FAILED`, reason `forgotten`, from
the same statements. It names no key, row, namespace or label set.

The cost is one bit. A writer of the namespace without the grant of a label learns that
the value it writes contains a text, as the policy compares texts after normalising them,
that was deleted or erased under one of the key's names, from a row it may not read. A
reader learns the same bit: a read of the past withholds a version whose value contains
such a text, a listing marks its restore refused, and a change request lists it as
refused. A writer of another label set in the same shadow learned it already, since the
shadow's refusals bind every write there. Not refusing would let a writer of the namespace
store a deleted text again under the other name, for readers the deletion meant to keep it
from. What the reads cost tells no more: how many statements follow a check's first read,
and what each reads, depend on the refusals both names hold, so every refusal read of a
request runs as uncounted work under its op (`ch.uncounted_in_request`), and a read that
takes a pooled connection of its own takes it inside. The request's `Server-Timing`, its
ledger row and its pool waits leave them out whatever the scopes hold, and
`system.query_log` still groups them under the op. What stays counted does not depend on
what the scopes hold, only on the caller's rows: the Postgres transaction a check runs on,
the write's own or the one `refused_rows` or `check_rows` opens, and what `lock_postgres`
sends there, one try of the namespace and erasure locks, the lock timeout and one lock per
user of the rows. A record logged during a refusal read, such as a statement's deadline or
retry warning, is logged once the read returns, as for any other statement. The check's
wall time still grows with what the scopes hold, as it does for refusals under one name.

The erasure's first step, `namespace_incarnations.bump`, records each named namespace's
new incarnation: the second the erasure was recorded times 10^9, also the row's version,
so a resumed run writes the same row and a replayed older erasure never takes a newer one
back. A label entry of an earlier incarnation is then held by no reader, whatever later
steps leave. The erasure ledger records whole seconds, so two erasures of one name
recorded in the same second share an incarnation: a label entry written between them is
still held after the second. `label_state.delete` deletes the namespaces' label sets and
removal entries and the named namespaces' label settings, so a later owner of the name
inherits none, and the item sets' rows of each erased mirror, so every label set that
carried one of its items loads short and is read by no one; `pg_label_state.delete`
deletes the Postgres twins. A privacy removal's whole purge of a document retires each
item set that holds it and then deletes the item rows that name it, by its mirror
(`document_purge.purge_documents`, in Postgres under its memory authority), so every label
set that carried it is read by no one, even once a document is written at the address
again and a write cites it ([per-item entries](#per-item-entries)); a purge below a live
head keeps them. A row of another namespace labelled with an erased namespace's earlier
incarnation, or carrying a removal of it, is held by no reader once the incarnation moves,
and the erasure reaches it as it reaches a derived row. `labels.label_reached_rows`
answers what it reaches: each shadow holding a label set with an entry naming the erased
name, and each target, with its shadow, whose summary holds a removal entry naming it, at
every incarnation below the one the erasure writes, so a later erasure of the name still
reaches what an earlier one left.

Who may erase those rows is the requester's reach, read at request time since a step runs
with no token: `begin_erasure` stores `labels.reach_plan` in the request row's `detail`.
The plan admits every reached row with auth off or for an org-wide admin; otherwise, for
each reached namespace whose target the requester administers, the label set ids of its
rows the requester's label scope reads (0 for a target's own rows; of a shadow's sets, the
first 50,000 the scope loads, `namespace_labels.SETS_READ_MAX`), at most
`label_removals_max` of them. An admin check of a reached target that cannot be read
refuses the erasure with a retryable 503 `grants_unread` before any saga starts, and so
does a reached shadow whose label scope is `shadows_unread`: its label sets, or the grant
of a namespace one names, could not be read, so the scope may lack a set the requester
reads. Every run and replay of the saga erases by the plan, so the plan never leaves out a
target or a set because a read failed. Postgres's ledger row keeps the request row's
`detail` as the saga registered it, so after a restore of either store `loom reconcile`
runs the step again with the same plan, and the reached rows the restore brought back go
again; the step marks nothing in the ledger row, since its Postgres and ClickHouse deletes
are one step. The step `label_reached.erase`, right after `namespace_incarnations.bump`,
first deletes the admitted Postgres heads of every namespace it reaches under its
authority, each with every revision (`steps_pg.delete_pg_reached`), whose delete waits out
every publisher that may still land a copy in ClickHouse. It then takes one namespace at a
time, a derived shadow right before its target: in a shadow it deletes the turns a capture
stored apart there beside the facts it takes, as told below, and then, in every namespace,
the admitted rows from every table that carries the label columns but the document tables
and drafts (`steps_labels.REACH_TABLES`). The documents of each namespace go only after
that. A key whose latest version is admitted goes whole, as the Postgres head does: every
version in its head and history, and in its dependent tables the admitted rows, or every
row once the key also holds a version the plan does not take (`steps_labels.FAMILIES`).
Deleting the reached version alone would serve an older one again. Each document draft
with an admitted version goes whole, every version (`steps_labels.reached_drafts`,
`delete_drafts`), since a draft's next version keeps the removals of the one it builds on,
as its text keeps what that version drew on, and its publish would store the erased
incarnation's removal on a document. A derived shadow stores no draft, so none is read
there. The drafts go after the documents, and a document the document steps take whole
takes its address's drafts. A draft at an address a hold covers stays, outside
`label_outside`, and its address's wait row names it (`label_reach.DRAFT_KEY`); the
release takes it by its id once no hold covers the address (`release_reached`). Meanwhile
no read serves it: the entry it carries names an erased incarnation, which lapsed for
every reader. A wait row that names a draft has a scope type of its own
(`DRAFT_WAIT_SCOPE`), which it keeps beside the versions of a document held there too,
since the drafts' row is written last: a build whose release knows no draft leaves it
waiting, where its release of a document's row would run the document steps at an address
that holds no named version, or take the named versions alone and leave the drafts. A
change request's ask goes as a row of its label (`steps_labels.requests_reached_where`):
it is stored in its memory's namespace whatever its label, so a shadow's reach takes the
target's asks whose label has a set, and a target's those whose label has none; a scoped
plan counts those it leaves too. A decision move that copies an ask into the other store
of its collection records the ask's label under that store before the copy, and the label
of an ask filed while the copy ran, once the copy wrote it
(`decision_moves._carry_ask_labels`), so the reach finds each copy at the target as it
finds the ask. A skill, whose reads fold every act and hide the skill while one act is
hidden, goes whole once the plan admits one of its acts and leaves none of those the
erasure reaches. A key whose latest version the plan leaves keeps it: its admitted older
versions go from ClickHouse, while a Postgres head keeps every revision, which the journal
holds until its horizon drops them. Each such version carries an entry of the erased
name's earlier incarnation, which no reader holds. A thread keeps its row: the row carries
removals for its title alone, the one text it derives from its turns, while its metadata
and run are the thread's own. So a reached thread's title is blanked with its removals
(`steps_labels._untitle_threads`): under the ClickHouse authority a newer version with no
title is written first, a page of threads at a time, then the reached versions go; under
the Postgres authority the head is blanked in place, in pages, whose publication carries
that version, and once every publication that may still send a titled version read before
the blanking has passed its lease, the reached versions of the projection go. The titler
titles the thread again from the turns left if one of them falls within its window
(`LOOM_CONVERSATION_TITLER_WINDOW_HOURS`) and enough of them are live
(`LOOM_CONVERSATION_TITLER_MIN_TURNS`); an older thread stays untitled.

Documents go last. A document whose latest version the plan admits goes through the
document steps as a released hold's do (`hold_waits.run_page`), a page at a time, which
take every version of the address with its chunks, postings and original. Those steps
delete by address, so each page's stored versions are read again first, sequentially
consistent: a document with a version the step's first read did not find is taken by the
versions read alone, its newer version staying, while a version written after the page's
read still goes with the page. One whose latest version the plan leaves, or does not
reach, keeps that version and loses its admitted versions alone
(`label_reach._erase_versions`). First go the originals no other stored version of the
namespace names, through the document steps under a filter that names those originals and
no document (`steps_labels.taken_originals`, `hold_waits.run_originals`). Then go each
version's chunks and postings, then its vector copies (`loom.chunk_ivf`), as the document
step `chunk_ivf.recentre` takes a document's: once no fill that read its chunks can still
write one, every cluster of the namespace's copy moves to the mean of its rows left under
the clusters lease, and the rows go. Then go the rows of each revision that no version
left holds, through the purge of named revisions (`speaker_documents.purge_revisions`):
its parse, turn map, held values, anchors, datasets, extractor audit samples and published
copies. A version that shares its revision with one that stays holds that one's text,
which stays. Each version's rows of `loom.documents` go last, since a rerun reads the
versions from them. In a derived shadow, once its documents went, so do the open row and
every version of each episode with a reached version the plan admits whose label no version
left at its address carries (`label_reach._erase_episodes`): the step took that version, a
tombstone or retired-version purge took it before, or a merge kept a newer one. The open
rows go first, since a rerun finds the episodes by their versions. An open row goes by its
episode's id: at its key the rows of an earlier episode end with that episode's tombstone,
written below the next episode's first row, so no other episode's open mark is served
again. Each episode version carries the label of the document version the episode
describes, withheld or served, so the version a merge keeps still names it. An episode a
version that stays carries stays. Left alone are an episode whose newest version an earlier
build wrote, which carries no label, once a merge took its labelled versions; the episodes
at an address a hold covers, which the step neither takes nor counts outside the
requester's reach; a withheld episode version that holds the text of a version other than
the one it names (a later document's close, a carry's section path, a section of the
replaced parse), which an erasure of that other version's label does not take; and a new
episode raised from another text's parse once that version's row merged away and a
retired-version purge took its chunks, which carries no label; and an episode a wave wrote
of an erased version's label once the sweep that would have taken it ran: its wave read
the label from the version's row before the row went and wrote after the step's sweep or
the release's second one, or wrote between the rows' delete and a second sweep a failure
stopped. None of them is served. A namespace erasure, a whole privacy purge of the address
and a user erasure of the user one of its rows or its open mark names take each of them,
and an erasure of the label a row carries takes it too. A document a hold covers stays,
with a `label_reached` wait row of the erasure that carries the erasure's reference and
whose `decision_keys` name the versions the step would take (`version:<n>`; such a row
names no decision), a `label_reached_drafts` row when the step holds drafts at the address
too, which it names (`draft:<id>`). A derived shadow holds no hold of its own: every
target of its target's holds keeps its documents, here as in the target's own erasure
([legal holds](legal-holds.md)). Once no hold keeps the document, the release leg
takes each draft its row names, by its id, then reads the stored versions and takes
the named ones (`label_reach.release_reached`): the whole document when no other
version is stored, and the named versions alone when it was written again during the
hold, since the release cannot judge a version the step never read; a version written
after the release's read goes with a whole document. A document it takes whole takes
every episode at its address. In a derived shadow, before the versions it takes alone
go, go the open rows and every version of the episodes of their labels that no other
version carries: the labels are read from the versions' rows of `loom.documents`,
which go last, so a release stopped part way reads them again while one is left. The same
sweep runs again once the versions went, with the labels read, for an episode a wave wrote
of one of them meanwhile: a pass raises an episode from a taken version's parse while it
is still in force, and reads that version's label from its row. An episode there whose
label neither a stored version nor a taken one carries stays. Their vector copies go at
the leg's index rebuild, which keeps the row waiting until they are gone, as for every
other runner. Meanwhile the receipt counts the document in `held_skipped` and
`waiting_on_holds`, a shadow's document under its target, only for a request with no
caller: such a document exists only in an org that may hold a labelled row, where a caller
with a principal is answered neither ([legal holds](legal-holds.md#counts-and-labels)). An
address whose wait row names drafts alone counts as one document. The memory index of each
namespace that lost a row, and the document index of each that lost a document or version
with vector copies, are built again at their next audit; the document index's rebuild is
asked for once the documents are gone, also when the step stopped part way, since a rerun
no longer finds them. A page of whole documents, in the step or at the release, reads the
document index's two tables, `loom.chunk_vectors_staging` and `loom.chunk_vectors`, before
its steps; a page whose documents had no vector copy in either reads both again after
them, once `chunk_ivf.recentre` waited out the index build's fill statements that may have
read their chunks, and asks for the rebuild when a copy is stored then; a page whose steps
or second read failed asks for it unread ([legal
holds](legal-holds.md#erasures-and-legal-holds)).

The reached rows a scoped plan does not admit stay, and are counted into `detail` as
`label_outside`: each version its table keeps once merged (a key's versions in one
partition count as their newest, a document's versions of other months each), each link
once, in `item_links`, less the versions a held document's wait row names, which its
release takes. An episode a hold keeps at its address is not counted: the requester
reaches it. `erasure.status` answers the count as `derived_outside_scope`. An org admin's
later erasure of the name erases those rows. A rerun recomputes the same rows whatever
merged since, and the residue census does not count them, since the requester does not
reach them.

A write whose label was computed before the bump is refused once the incarnation moved
([storing a labelled write](#storing-a-labelled-write)): it checks where it stores its
label state, and a writer whose insert comes long after checks again right before the
insert. A write that checked right before the bump can still store its row after the step
read what the name reaches, and so can a restore, its reconcile or a declassify rewrite,
which store the labels rows carry as they are, and a derivation (an embedding, a record, a
summary) that read a reached row before the step deleted it and copies the row's label. So
the namespace's residue census reads the reached rows again as the step reads them and
counts those the request's plan admits that are still stored (`label_reach.residue`): the
rows of each table the step erases from and the change requests' asks it takes as rows of
their label, read in a statement of their own (`steps_labels.count_reached`), the document
versions at an address no hold covers, the document drafts at such an address, by their
ids, outside a derived shadow, which stores none (`label_reach._reached_drafts`), and
under the Postgres authority the heads (`steps_pg.count_pg_reached`), each as
`label_reached:<table>`. A count fails the erasure's try and reopens
`label_reached.erase`, whose next run erases them. An episode is not counted, since a
version that stays may still carry its label. A row of such a write or derivation stored
after the census stays once the erasure completed: that needs its check, or its read, and
its insert further apart than the erasure's steps from the bump to the census. No reader
holds its label, and it stays until `loom erasure-re-verify --completed-since` counts it
for the completed erasure and, with `--resume`, runs the step again under the request's
plan ([maintenance](../operations/maintenance.md#erasure)), or a later erasure of the name
erases it. A plan that names the label sets it admits fixes them when the erasure is
requested (`labels.reach_plan`), so a late row stored under a set first stored after the
request is outside it: the step, its census and the re-verify leave the row, which
`derived_outside_scope`, counted by the step before it landed, does not count either, and
it stays until an erasure whose plan admits its set.

A document a content shard holds is reached by neither the step nor its census, though
its head carries the label (`content.heads`, `label_scope.CONTENT_HEAD_TABLES`): the
step's document legs take a cell document through the document steps, and a shard's
document leaves only through that shard's own steps, under its namespace's writer leases
and document keys ([content shards](content-shards.md)), which an erasure of another
namespace does not take. Such a document stays, served to no one once the incarnation
moved, until an erasure of its own namespace drops it.

A capture's turns stored apart go with the facts it stored beside them. Their evidence
rows (`loom.memory_evidence`) carry no label column, so in a derived shadow the step finds
them through the rows it takes, before it takes them, in one statement
(`steps_labels.reached_turns`): the turns that the links of a memory key it takes name
(`loom.memory_belief_sources`, by every memory id the key's versions hold in its
namespace, the taken ids, each link in any version, a retired one too), and those that a
reached raw-turn chunk copies (`loom.memory_chunk_sources`, under the chunk's agent) whose
evidence row the chunk's user holds. So the turn of another capture that chunked the same
text under another user or agent stays; two captures of one user and agent in a session
that chunk the same text share a chunk row, and a reached one names the turns of both. A
capture links the facts it stores in the target to the turns it stores apart as well, so
under an org-wide plan the links of a key of the target that the plan takes name turns
too. Those links tell nothing of a turn's label, which is that of its capture's rows in
the shadow, so a plan that admits some of the shadow's label sets leaves a turn that only
the target's keys it takes link, and so does a plan that admits none of the shadow's rows,
which reads none of its turns.

A named turn stays while a row the step leaves names it, so the step takes no turn that a
memory that stays may cite. The step tells a memory by its namespace and id: a person's
kept version in the shadow and the shared row in its target can hold one id, and each
keeps only the turns its own links name. A restore of a namespace into itself under
another agent (`rebind_agent`) keeps each memory's id under that agent's key beside the
first, in the target and in its shadow, and a link names no agent, so a memory that a key
the step takes holds stays while a key the step leaves holds it too: under the ClickHouse
authority the step reads, once for each namespace whose ids the turns it would take carry,
the taken ids that a row of `loom.memory` under a key it leaves holds
(`steps_labels.shared_ids`), and keeps a turn a live link of such a memory names. A link
keeps a turn only while its newest version is live: a write that stores a memory's id
under a label that reads its links wider than the label their turns were read under
retires them (`apart_turns.retire_links_of`), and no reader follows a retired link, so it
keeps no turn. A link written again in the second its retirement's tombstone is dated
ties with the tombstone and reads as live (`link_rows.TIE_TO_LIVE`), so it keeps its turn,
since an erased turn cannot come back. If a merge then keeps the tombstone, the turn is
left with no live link, and neither the step's census nor a rerun finds it again: an
erasure that reaches it through the link's memory, by that memory's writer or its label,
or an erasure of the namespace takes it. A row the step leaves is a live link of the
shadow or its target by a memory that is not a taken one: a fact of the same capture whose label settled otherwise,
a key whose newest version the plan leaves, a memory of the target, or a memory whose copy
has not reached ClickHouse, which under the Postgres authority is published after the
commit. The taken ids count the keys of the target that the plan takes, since the step
reads a shadow's turns before it deletes a row of the shadow or its target. It is a
raw-turn chunk the step leaves, under the turn's own user and agent: one neither reached
and admitted nor a dependent the step takes with its key, which it does only for a key
that also holds a version the plan does not take, such as a chunk of a set the plan
leaves. And it is a link held for retry (`projection_failures.held_link_turns`), every
active failure of the evidence links of the shadow and of its target read before the links
are: one of the target's own rows, whose retry links whatever row each of its keys then
holds, and one of rows stored apart whose retry links a memory that stays to that turn:
the failure's recorded links name the turn for the memory, or record none for it, and the
retry then links it to every turn the failure names. A memory stays while the authority
holds it, a tombstoned one too, and the step does not take it: under the ClickHouse
authority a row of `loom.memory` in its namespace under a key the step does not take
(`steps_labels.staying_ids`), under the Postgres authority a head. One the authority no
longer holds is gone, and the retry gives it up.

Under the Postgres authority a memory stays while it has a head, whatever its ClickHouse
copy says. The step deletes the heads of every namespace of the plan before it reads any
turn, and a link or held failure of a memory whose head is left keeps its turn
(`derived_erasure.live_ids`, which asks each namespace for the ids its own links and
failures name): one whose copy still reads as a version the step takes is kept too, as
when a revision, which keeps the memory id, moved the head off the reach and its copy has
not landed. A write that revises a head the step deleted starts over as a new memory, with
a new id. Under the ClickHouse authority the rows are the memories, and a version a write
lands on a taken key between the step's read of the turns and its delete of the key's rows
keeps the key while the turns only its links named are gone: the step deletes a shadow's
rows right after its turns, then its target's, before it reads another shadow's turns or
deletes any document, so that span holds the turns' deletes and the rows' deletes of the
shadow alone, and of its target for a target key.

When in doubt the step leaves the turn. A turn that a link names by a memory id that never
lands, or of a memory deleted since, whose links outlive it, stays, which no read serves,
and the census does not count it. So does a turn that a held failure names whose retry,
once the erasure ends, gives up: one of the target's own rows that finds no row at its
keys, and one of rows stored apart whose memory is tombstoned, which the retry does not
link. So does a turn that only the target's keys the step takes link, under a plan that is
not org-wide.

The step deletes the turns as a person erasure deletes the turns of a fact it erases
(`derived_erasure.shadow_turns`): the chunks that copy them first, each bound to the agent
of its link to the turn and the user of the turn's evidence row, then the evidence rows, a
slice of the turns at a time with the sessions they are in. A reached raw-turn chunk stays
for the step's delete of the reached rows, which comes next. Every row that names a turn
so goes after it: a rerun of a run cut off part way finds each turn left again, and a
person erasure that runs in between still finds each chunk's user through its turn. The
census counts the turns that the reached rows of the shadow and its target the plan admits
still name, read as the step reads them, as `label_reached:loom.memory_evidence`, and the
chunks that copy them as `label_reached:loom.memory_chunks`, beside the reached chunks: a
reached fact or chunk a late write stored after the step's read fails the try with its
turns, and the step's next run takes them. A turn that no reached row names when the step
reads stays: one of a capture whose links land after the step took its facts, which needs
its label check and the insert of its links further apart than the bump and the step's
read, and one that only the links of a reached head whose copy never reached ClickHouse
name. Such turns stay until an erasure of the target's namespace, of the session or of the
user they are stored under.

An erasure's counts take rows no reader is served whole: the shadow's rows of every label
set, which each namespace and user step deletes and each census counts, the reached rows
`derived_outside_scope` counts, the shadow's documents a legal hold keeps, and the org's
idempotency and transfer rows. So a caller with a principal reads a namespace,
namespace-list or user erasure's receipt without its counts, and every reader a session
erasure's, decided by the scope and the caller before any count is read
(`receipts.counts_withheld`, which withholds for a scope it does not name). The answer sets
`counts_withheld`, the request that runs the saga holds its store figures back, and the
audit rows of those scopes are cut as such a caller reads them ([counts
withheld](../features/memory/retention-and-erasure.md#counts-withheld)). With auth off no
reader is hidden a row, and the counts stay. An org admin is still told a completed
namespace or namespace-list erasure's counts of the erased namespaces' own rows where the
state its run recorded shows that no row of them could be hidden from the admin
([erasure receipts](#erasure-receipts)).

`namespace.delete`, which keeps the data for a restore, moves no incarnation. A user
erasure deletes the label sets that hold a person entry of the user, plain, kept or in a
bot's form, in any case, under any spelling the directory ties to the user that their
account alone holds (an entry declared under an address too), in both stores; a run's
read of a person entry names that person among its `subjects`, and a change request's ask
carries the label of what its agent read, so the same erasure reaches both. A run's item
reads go with their mirror's namespace erasure, the user erasure
of a person they were read as or for, their session's erasure, and the person erasure of
their namespace or mirror when they name its person by an address or chat member id that
is no Loom account and name no Loom user (`speaker.receipts` for the item rows of
`loom.run_reads` in ClickHouse, `speaker.pg_reads` for `run_read_items` in Postgres); a
privacy removal's whole purge of a document deletes the item reads of its address, by
`item_bloom` in ClickHouse and by `run_read_items`' namespace index in Postgres
(`pg_run_read_items.delete` takes the other scopes there).

A reader who goes on asking for an erased namespace, or goes on reading in an erased
session or as an erased user, records more reads. So each scope's residue census counts the
reads recorded up to the second the erasure was recorded in, in both stores, and a
later one does not fail the erasure; the step deletes every row it finds. The item reads of
a session and of a user are bounded the same way. Those of a namespace all count, since each
holds an address: once the namespace's documents and mirrors went, no read serves an item. A
read answered before the last of them went, a held document's mirror included,
can record one behind the step; that fails the erasure's try, and the next try deletes it.

Publication requests go with their shadow's namespace erasure (`label_state.delete`, which
deletes the shadow's requests before its label sets), and with the user erasure of a person
they name as their person or as a holder, under any spelling the directory ties to the user
that their account alone holds, in both stores; the residue census counts both. A request
holds no row content: it names a version by its id, label set and content hash.

### Erasure receipts

A completed namespace or namespace-list erasure tells an org admin the counts of its steps
and stores that hold only rows of the erased namespaces the admin is served, decided from
the caller's scope and the state the request recorded before its steps, never from a row
(`server/erasure/domain/count_readers.py`). Before any step, the request records a
`count_state` in its ledger row's `detail` (`count_state.with_recorded`): whether the org
may hold a labelled row, and the erased names an org admin's own reach does not open by
itself, which are restricted namespaces and restricted code namespaces, collections,
repositories and namespaces under a default label. The label state is read from the store
each time, the org's removal entries and then its label sets, each a sequential decision
read (`namespace_labels.may_hold_labelled_rows_now`), never as a process keeps it: a
process with no label scope loader, the workers child that runs `namespace_gc` and the
recovery worker or the CLI, answers `label_scope.may_hold_labelled_rows` as holding none,
and a cached answer can lag a label set another replica stored. The repository registry is
read once for all the names (`repositories_read_once`). The run that completes the saga
records the state again over the first, a yes of either staying a yes and the names of
both kept, and stamps it with its completion time (`count_state.recorded_again`). A state
that cannot be read is not recorded or stamped, and the receipt then tells no count. A
saga that reached a mirror needs no word in the state: it marks its row before the step
that reaches the mirror, and a marked row answers codes alone.

The caller is told counts only when each of these holds (`count_readers.cut_for`):

- the saga completed and its state's stamp is the row's `completed_at`, so a saga a build
  N-1 registered, or that a run of one completed, tells none;
- the state names no labelled row: a label keeps a shadow's row, or one carrying a
  removal, from a reader, and the count of every store such a row fed follows it;
- the caller is an org admin of the row's org on its own token, with no narrowed audience
  (`authz.org_reach`, `reach.narrowed`);
- each recorded name is still such a name now, and the caller reads it: a collection
  among its readable collections, any other name that its org-wide read shows
  (`auth_context.org_wide_read_shows`). A name that is no longer one, such as a namespace
  whose default label the erasure removed, is one the caller cannot be shown to read, and
  a directory or grant read that fails tells nothing either.

The receipt then tells the steps of `NAMESPACE_STEPS` and the census keys and stores of
`NAMESPACE_STORES` of reach `scope`: each step deletes by the erased names' namespace
column alone, rows an org admin reads, and each census key counts by the namespace
predicate alone, owned by a step of the same reach. A caller that also wields
`platform_admin` is told those of reach `platform`, the instance transfers, whose bundles
`instance.transfer.list` serves a platform admin alone. Every other step reads
`rows_affected` 0 and the note `withheld`, every other store no `residue` and `rows`, and
`census` and `derived_outside_scope` stay null: the idempotency cache of every caller, rows
of other namespaces that quote or link the scope's or carry its label, the conversation
step and its turns, threads and turn embeddings, and any step or store the tables do not
name. An org admin reads another writer's turns only within its session reach
([session reach](security.md#session-reach)), so a count of the erased turns could follow
turns it is not served. The held documents and the owner notices' documents, which lie in
the erased namespaces, are told, and `counts_withheld` stays true on a receipt that leaves
any count out; the dashboard and the `loom` CLI count a hold's documents where the receipt
tells `held_skipped`. An `erasure.list` row holds only counts of the erased namespaces, so
it answers them and `counts_withheld` false where `erasure.status` tells them.
`tests/unit/test_erasure_count_readers.py` checks each table entry against the saga's
steps and census, the stores counted under the Postgres authority alone included, and that
a step or store the tables do not name is left out.

A user erasure takes the user's rows in every namespace, their own personal collection
among them, which no admin reads, so it tells no principal its counts, and a session
erasure tells no reader. The audit rows and the request's store figures stay cut for every
caller with a principal.

## Rolling upgrades

The migration that adds the columns refuses to run while a namespace whose name ends in
`~derived` is registered or holds live rows (`prechecks.no_shadow_names`): once this build
serves, no request reaches such a namespace, and an erasure of the name before `~derived`
would erase it too ([rolling upgrades](rolling-upgrades.md), rule 671).

During an upgrade a build that does not know the columns writes version rows without them.
Before any build writes a removal entry or a default label, every live build carries the
columns and reads the settings (`label_scope.LABEL_READER_MIGRATION`), so an older build
refuses a namespace with a default label instead of serving it. A write whose label names
a namespace waits until every live build runs the run-reads migration
(`label_scope.LABEL_MIGRATION`); until then it is refused 503 `OVERLOADED` with reason
`rollout_incomplete` and `retry_after_s` 30, and nothing is stored. A write whose label
only removes namespaces waits for the reader migration the same way. The build before this
one runs the run-reads migration too, so this build stores labelled rows while that build
still serves. That build computes no label: it names the label fields in `ignored_args`
(`labels`, `derived_from_run`, `derived_from_complete`, and `derived_from` on the memory
writes) and stores the write unlabelled in its target, where every reader of the target
reads it. Its answer has no `label_checked`, so the SDKs report the fields as not applied
(`server/operations/applied_fields.py`). It serves no shadow row, since it leaves every
shadow out of each read, so a row this build stored labelled stays hidden from it. Its
conflict resolver, which skips no shadow, finds no shadow row to judge, since this build
flags none and leaves none owed.

A token from a build before this one names no credential kind, and its writer rules are
read from its other claims; a build before this one ignores the `ck` claim. Such a build
admits no person entry, so it serves no row that carries one, and reads no person's run:
turn `label_person_writes` on once every replica runs this build, since an older one
stores a person's write there without its run's reads. It reads a person entry this build
recorded in a run as it reads a namespace's entry, with `#0` after it, so a bot's write it
serves from that run carries `user:<p>#0` or `user:<p>/<bot>#0`. This build reads either
as P's entry for a user erasure and for a write that cites the row
(`label_scope.person_of`); P reads the row only through the bot form. A user erasure that
a build before this one runs finds only the plain person entry, so it leaves a label set
that holds the user's entry in a bot's form, which a write of this build stored, and its
census does not count it: run a user erasure that ran during the rollout again once every
replica runs this build.

The build before this one stores a bot's write that declares nothing after reading
nothing, on a stable op, unlabelled in its target, answers `label_checked: false` with
`label_unchecked_reason`, and counts it in `loom.write.derivation_missing` with no
`outcome`; this build refuses it. The row the older build stores has the shape of any
unlabelled write, which this build reads as it reads the others, and the counter's sum
covers both.

A working-memory write whose label names a namespace also waits until every live build
reads a block under both names (`label_scope.LABELLED_BLOCKS_MIGRATION`, a marker
migration): until then it is refused 503 `OVERLOADED` with reason `rollout_incomplete`,
and nothing is stored. A build below that migration, after a rollback to it, reads a
block by its key (`working_memory.get`) and writes it under its target alone. Over a block
stored in the shadow it finds the target's tombstone, or no row under Postgres: its
`append` stores the addition alone, its `replace` answers 404, and each write it stores is
unlabelled, under the target, and newer than the shadow row. A reader of both names on
this build is then served that newer row, and this build's next write retires the shadow
row, so the shadow's earlier text is lost. On ClickHouse, such a build that runs
`label_scope.LABEL_MIGRATION` takes the label condition in its render and scratchpad
reads: they also serve a shadow row the reader may read, beside any live target row of
the same key, so after such a write its render can serve two blocks under one key. Do not
roll back below that migration once a working-memory block is stored in a shadow:
`loom doctor --rollback-to` names each such block (`rollback_labelled_blocks`). No row
reaches a reader its label leaves out.

A build that does not run migration 420 (`label_scope.DERIVED_LABEL_MIGRATION`) drops the
label columns of a derived row it rewrites: an entity summary, a community, a thread, a
link, a facet or a derivation record. Until every live build runs the migration, a
derivation leaves out every row that carries removals, so no derived row needs them. Such
a build has no `label_reached.erase` step, and a namespace saga it resumed would complete
without it, as one a build before migration 539 (`539_document_mark_labels.sql`) resumed
would complete leaving a derived shadow's reached episodes, and one a build before
`label_scope.LABEL_REACH_TURNS_MIGRATION` resumed would complete leaving the turns a
capture stored apart there, which no census finds once their facts are gone: until every
live build runs that last migration, a `namespace` or `namespace_list` erasure whose reach
names another namespace answers 503 `OVERLOADED`, reason `rollout_incomplete`, and starts
no saga; one that reaches none runs at once. The reach is read from the label state, which
outlives the rows an earlier erasure deleted, so such a name waits for the rollout too.

The build before this one stores a write whose label names an earlier incarnation of a
namespace, and its census does not count the reached rows, so while it serves a namespace
erasure can complete beside such a row, served to no one. `loom erasure-re-verify
--completed-since` from this build counts it, and with `--resume` erases it
([rolling upgrades](rolling-upgrades.md), the rule on label entries an erasure
replaced).

A build before `label_scope.PER_ITEM_LABEL_MIGRATION` reads a label set by its entries
alone, so it would serve a row whose label carries items to every reader those entries
admit, and a build before `label_scope.PER_ITEM_WRITE_MIGRATION` reads them but stores its
own revision, consolidation, declassification or copy of such a row without them:
`loom doctor --rollback-to` refuses a rollback below the second while a shadow row's
label set carries items, and under the Postgres memory authority while any label set
carries items.

A build before `label_scope.PER_ITEM_MIGRATION` records no item read: until every live
process runs it, no process records one. A run that read a mirror by the newest beat of
such a process and the margin after it, or with no item entry of it under that run, holds
a write from it for good; a bot's token run that read one by then holds the bot's content
writes until that time leaves `labels_token_run_window_s`
([per-item reads](#per-item-reads-and-attribution)).
`isolates_contexts` is refused until then, and the tokens of a bot registered with it are
refused by that build until they expire (`loom doctor --rollback-to` names each such
bot).

A write that per-item reads attribute is stored only once every live process records item
reads and reads a label set's items (`PER_ITEM_MIGRATION`), every live process's person
erasure tells per-item rows apart (`PERSON_PER_ITEM_MIGRATION`, in
`server/erasure/domain/per_item_rows.py`), and every live process keeps a row's items on
each write over it (`PER_ITEM_WRITE_MIGRATION`, a migration with no statement), and every
live process leaves a person's kept version beside the shared one
(`KEPT_SIDES_MIGRATION`, a migration with no statement), four marks of separate
migrations (`labels.per_item_ready`): until all four hold, it is refused 503
`OVERLOADED`, reason `rollout_incomplete`, and nothing is stored. A build
before this one names `per_item_outcome` in `ignored_args`, on the bulk ops too, where it
is a top-level field.

A build before `label_scope.LINE_PER_ITEM_MIGRATION` (migration 466) reads a task row, a
task event, a run, a run intent, a run board row and a run check without their line, so it
would serve a kept line's text and copy a row forward without its line: a task write, a
run board write, a `run.complete` or a `run.intent` whose line carries an item is refused
503 `OVERLOADED`, reason `rollout_incomplete`, until every live process runs it, and
nothing is stored. While some live process records no item entries
(`run_reads.items_recorded`), a line of a bot, or of a person into a namespace that labels
people's writes, whose run read an access mirror is refused the same way, as such a memory
write is. `loom doctor --rollback-to` refuses a rollback below it while a task, task
event, run, run intent, run board row or run check carries a line with items
(`rollback_task_lines`).

A build before `label_scope.TURN_PER_ITEM_MIGRATION` (migration 499) would fold a turn its
thread's derived shadow holds into a compaction summary every reader of the thread reads,
number it apart from its thread and leave it behind when its session is deleted: a turn
whose per-item reads attribute it is refused 503 `OVERLOADED`, reason
`rollout_incomplete`, until every live process runs it, and nothing is stored.
`loom doctor --rollback-to` refuses a rollback below it while a turn carries a label set
(`rollback_conversation_turns`).

A build before `label_scope.CAPTURE_TURNS_MIGRATION` (migration 507) erases a session's
evidence rows in its target alone and none of its chunks, and its person erasure leaves the
turns stored beside a fact it erases, so either would leave the turns a capture stores
apart behind and pass its census: a capture that per-item reads attribute stores its turns
in the derived shadow only once every live process runs it, and stores none of them before
([outcomes](#outcomes)). `loom doctor --rollback-to` refuses a rollback below it while
`loom.memory_evidence` holds a row in a derived shadow, or `loom.memory_chunks` a
capture's raw-turn chunk there (`rollback_capture_turns`).

A build before `change_requests.LABEL_MIGRATION` (migration 558) reads no change request
ask's label, so it would show an ask's text to every reader of its memory and accept it
under the deciding person's label alone: an ask whose label names a namespace, a removal
or an item is refused 503 `OVERLOADED`, reason `rollout_incomplete`, until every live
process runs it, and nothing is filed. An ask that build stored records no label, and its
accept is refused 422 `label_not_recorded` ([revisions](#revisions)).
`loom doctor --rollback-to` refuses a rollback below it while a change request, waiting or
decided, holds an ask whose label names something (`rollback_change_request_labels`): a
decision keeps its asks, so only a roll-forward clears the check.

`ops.capabilities` and `GET /v1/whoami` answer `write_labels: "enforced"` once every
live build labels each write that computes a label, that is once each runs the
working-memory gate (`label_scope.LABELLED_BLOCKS_MIGRATION`), and `"pending"` before. A
client built with `require_write_labels` sends an op the registry marks `stores_content`
only once it reads `enforced`, from the `STORES_CONTENT` table each SDK generates; before,
the call fails with the SDK's not-applied error, naming `write_labels` with nothing stored
([upgrades](../operations/upgrades.md)). Those ops, `memory.set`, `memory.pin`,
`knowledge.upsert`, the working-memory writes and the bulk writes (`memory.bulk_set`,
`memory.import`, `knowledge.bulk_add`), are the writes the option gates. A revision
(`memory.update`, `memory.update_by_id`, `memory.amend`) and `memory.move` compute their
label from the writer's reads ([revisions](#revisions)) but are sent whatever the option,
and every other write of content, such as `knowledge.add`, is stored unlabelled whatever
the option. A build at the
label-write migration (`label_scope.WRITE_LABELS_MIGRATION`) labels the other writes, but
names the label fields of a working-memory write in `ignored_args` and stores the block
unlabelled, a block sent with no label field included, so while such a build serves this
build answers `"pending"`. That build answers `"enforced"` itself once every live build
runs the label-write migration, and an SDK keeps `enforced` for the client's life: during
an upgrade from that build, a client whose first read reaches one of its replicas sends
working-memory writes from then on, and one that lands on such a replica is stored
unlabelled. Finish the upgrade before relying on `require_write_labels` for
working-memory writes, or send a label field, which such a replica names in
`ignored_args`, so the SDK raises its not-applied error with the block stored. A build at
the working-memory gate that computes no label for a bulk write's entries answers
`"enforced"` as well, and so does this build beside it: during an upgrade from such a
build, a bulk write that lands on one of its replicas stores its entries unlabelled.
Finish the upgrade before relying on `require_write_labels` for bulk writes, or send a
label field on each entry, which such a replica drops and answers no `labels_applied`
for, so the SDK raises its not-applied error with the entries stored.

A build before disclosure stores nothing for either step as the dashboard sends it, the
preview with `dry_run: true`: `memory.set` runs its own dry run and names `disclosure` in
`ignored_args`, and `memory.update_by_id` refuses `dry_run`, and both ops
`preview_sha256`, as below. A disclosure sent with neither `dry_run` nor
`preview_sha256`, which this build answers as a preview, is a write there: `memory.set`
stores it under the label it would carry anyway, and `memory.update_by_id` writes the
row's next version unchanged, each naming `disclosure` in `ignored_args`; neither widens
who reads the row. A confirm waits for `labels.per_item_ready` as a write drawn from
per-item reads does. A rollback below the release that reads a source's disclosure option
is refused while a registered source turned it off (`loom doctor --rollback-to`,
`rollback_disclosure_off`): the older build writes the source's controls without it, and
the source allows disclosure again once the deployment rolls forward.

A build before publication requests answers `memory.publish_request` and
`memory.publish_decline` as unknown ops, serves `whoami` without `publication_requests`
(read as 0) and a label view without `can_request_publication`, so the dashboard offers
neither, and its reads render no requested version: a holder it serves reads no requested
row, which is narrower, never wider. It also withdraws no request on a revision, so no
request opens until every live replica runs this build, and an erasure it runs during the
rollout finds none to leave. After a rollback to it, an erasure it runs leaves the requests
that name the erased user or lie in the erased namespace, and `loom erasure-re-verify` does
not reach the table: run that erasure again once this build serves alone. A deployment
that moves to the Postgres memory authority carries no request over: one still open in
ClickHouse at the switch admits no one once Postgres serves and is no longer counted for
its holders, a declined one leaves its person's worklist, and the person asks again from
the memory's drawer, which shows no request.

A build before the label item upkeep lists neither `label_item_gone` nor
`kept_person_inactive` (it names them in `unknown_kinds`), answers
`memory.delete_unreadable` as an unknown op and runs no upkeep; the rows those kinds list
read for nobody on it too. Its namespace erasure has no step for `loom.label_items_gone`,
so the upkeep of this build writes no row there until every live replica runs migration
498, and `label_item_gone` lists nothing until then. Before a rollback, delete the table's
rows, then again once every process of this build has exited: the older build would keep
there the sets of a namespace it erases. The rows hold ids alone, and the next walk of this
build writes them again ([rolling upgrades](rolling-upgrades.md#the-rules)).

An op that is not read-only refuses an unknown `dry_run` or `preview_sha256` argument with
422 `UNKNOWN_ARGUMENT`, naming the keys in `ignored_args`, and changes nothing
(`server/transport/arg_check.py`). A client that sends a dry run to a replica that does
not know it gets a refusal, never a real write. A read-only op still serves and reports
the key.

An audit row without `row_labels` is served to every reader of its namespace as stored. No
release stores a labelled write before the first release after 1.4, which also writes
`row_labels`: 1.4 ends at migration 119 and computes no label, and the upgrade from it is a
full stop, so no 1.4 process reads an audit row that holds `row_labels`
([rolling upgrades](rolling-upgrades.md), rule 825). For the same reason no 1.4 process
writes the ledger row of a request that touched a labelled row, or stores the answer of
one, and a stored answer without `touched_labelled` is of a call that touched none
(rule 889).

Do not roll back below this release once a row carries `reach_removed` or a setting names
a default label: an older build drops the columns from the rows it rewrites and serves
the namespace ([upgrades](../operations/upgrades.md)).

## Related

- [Sharing](sharing.md): grants, collections and reading for an audience.
- [Storage layout](storage-layout.md), [rolling upgrades](rolling-upgrades.md).
- [Security](security.md): the gate and restricted namespaces.
- [Per-item labels](per-item-labels.md): the design of per-item entries and the alternatives
  not taken.
