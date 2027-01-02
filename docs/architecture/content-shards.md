# Content shards

Under the Postgres authority, a deployment with content shards keeps each content
namespace's documents in a shard: a ClickHouse database in a content warehouse, apart from
the cell's own service. This page describes the tables every shard holds, how the migration
runner applies them, and how the erasure, label and governance registries classify them.
The [content directory](content-directory.md) maps each namespace to its shards, and each
namespace's [writers](content-writers.md) make every change to its documents there.

ClickHouse-only and Loom Lite never create or read a content database: only the content
modules and the fault gate call the shard schema's runner
(`tests/unit/test_content_directory.py`).

## The schema

The shard schema is the numbered files of `schemas/content_migrations/`.
`schemas/content_schema.sql` is every table as the files leave it, generated from their text
by `python scripts/codegen/content_schema.py` and checked by `make lint`. The runner
(`server/core/schema/content_migrate.py`) applies the files to each shard's database against
that database's own `_migrations` ledger, under the rules of the cell's
[migrations](../development/migrations.md): additive only, and an applied file never edited.
ClickHouse retypes no sort-key column, puts no column into a key ahead of another and
changes no table's index granularity, so a file that changes any of them drops the table and
makes it again, after a statement that refuses a shard where the table holds a row
(`005_lexical_layout.sql`): no such file drops a row. From `015_embed_queue_by_time.sql` the
statement counts the table's rows, which skips those a lightweight delete hid
(`system.tables.total_rows`, which the earlier files read, counts them until a merge drops
them), and the file first makes the new table if none is there: the ledger takes a file's
row after its last statement, so a run cut after the drop runs the file again from the top,
and the refusal then counts that empty table. Table names are unqualified: the runner
connects to the shard's database, so a warehouse holds several shards, each with its tables
and ledger.

The rows of `postings` do not depend on the granularity, so on a shard that
`008_postings_granularity.sql` refuses the operator keeps them aside while the runner makes
the table again. From the rename to the drop nothing else may reach the shard: no ingestion,
restore or move, no erasure pass or namespace drop, no masking or compaction pass, no
recount and no search. A delete in that time misses the rows set aside, which then come
back, and a search fails or finds too few postings. In the shard's database:

```sql
RENAME TABLE postings TO postings_kept;
-- run the runner on the shard, then:
INSERT INTO postings SELECT * FROM postings_kept;
DROP TABLE postings_kept SETTINGS max_table_size_to_drop = 0;
```

`max_table_size_to_drop = 0` lifts the size limit past which ClickHouse refuses to drop or
empty a table. The `INSERT` commits its parts as it writes them, so one that fails partway
leaves some of the rows in `postings`, and running it again would copy them twice. A failed
`INSERT` may also still be running: a client or proxy that gives up does not stop it, and
`TRUNCATE` does not wait for it. After a failure, stop the copy first, then empty `postings`
and copy again: `postings_kept` still holds every row. The warehouse's other shards may run
the same statement, so the search for the copy names the shard's database:

```sql
-- on ClickHouse Cloud: FROM clusterAllReplicas(default, system.processes)
SELECT query_id FROM system.processes
WHERE current_database = currentDatabase() AND query LIKE 'INSERT INTO postings%';
-- on ClickHouse Cloud: KILL QUERY ON CLUSTER default WHERE ...
KILL QUERY WHERE query_id = '<id>' SYNC;
TRUNCATE TABLE postings SETTINGS max_table_size_to_drop = 0;
INSERT INTO postings SELECT * FROM postings_kept;
```

On a shard that `015_embed_queue_by_time.sql` refuses, the same steps with `embed_queue` for
`postings` keep its queued chunks, while no writer and no drain reaches the shard.

Before it makes any table, the runner reads, on the warehouse's writer service, the database
engine, the hosts `system.clusters` lists for the database (a row for each replica of each
shard of its cluster) and the merge pool's size. A self-managed `Replicated` database on
more than one host is refused (`ContentShardReplicated`): there
`select_sequential_consistency` covers only quorum inserts, and every `placement` and head
read relies on it. Every listed host counts, an inactive one too, since it comes back. On
ClickHouse Cloud the tables are SharedMergeTree, where a sequential read sees every
acknowledged insert.

## Keys and identity

Every key leads with the directory's numeric `(org_id, ns_id)`, except those of `segments`,
`vectors` and `chunk_terms`, which put the content version ahead of them ([Partitions and
parts](#partitions-and-parts)), and `embed_queue`'s, which puts the time a chunk was queued
between them ([the embedding drain](#the-embedding-drain)). Every row carries the identity
tuple `org, namespace, agent, user_id, session_id`, `user_id` and `session_id` defaulting to
`'-'`, and `ins_time DateTime64(3) DEFAULT now64(3)`, which a move and the erasure passes
read. The rows derived from a document's text or access carry only their ids:

| Table                     | Holds                                                                                     |
| ------------------------- | ----------------------------------------------------------------------------------------- |
| `postings`, `term_df`     | a chunk's terms, and per term the chunk and posting counts; no `ins_time`                 |
| `pair_postings`           | a chunk's kept-term pairs, as postings; no `ins_time`                                     |
| `chunk_terms`             | a chunk's term ids, their counts in it, its length and its keys' keyed HMACs              |
| `vectors`, `vector_codes` | a chunk's int8 vector of record with its scale and input HMAC, and its sign code and list |
| `vector_centres`          | a slice's IVF centres per model and generation                                            |
| `access_principal_groups` | per principal and source, a bitmap of the access-group indexes that name it               |

A document-keyed row's identity is its head's. A term row in term order would carry a random
`ins_time` on each of a chunk's rows, so postings, pairs and term counts carry none; a move
copies postings and pairs whole and from the batch logs, and term counts summed ([moving a
namespace](#moving-a-namespace)).

## The tables

| Table                                                | Engine and key                                                                                                                       | Read                                                                                                                                                     |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `heads`                                              | ReplacingMergeTree(`head_version`), `(org_id, ns_id, doc_key, content_version)`                                                      | one row per document version: state, address, access group, wrapped document key and `key_no`, sealed metadata `enc`, label head columns, person columns |
| `segments`                                           | MergeTree, `(content_version, org_id, ns_id, doc_key, chunk)`                                                                        | the sealed [segment](#segments), its window's span, its end, its version's chunk count and its chunk's `hidden`, `hidden_passage` and `hidden_reason`    |
| `vectors`                                            | MergeTree, `(content_version, org_id, ns_id, doc_key, chunk, model)`                                                                 | rescoring and the masking pass, by key                                                                                                                   |
| `vector_codes`                                       | ReplacingMergeTree(`ins_time`), `(…, model, list, doc_key, content_version, chunk)`                                                  | the code scan, one list's rows at a time                                                                                                                 |
| `vector_codes_org`                                   | ReplacingMergeTree(`ins_time`), `(org_id, model, list, ns_id, doc_key, content_version, chunk, summed)`                              | a whole-org search's scan of its org's lists ([org lists](#org-lists))                                                                                   |
| `vector_centres`                                     | MergeTree, `(…, model, generation, level, list)`                                                                                     | the list choice; a row marks a generation complete                                                                                                       |
| `access_principal_groups`                            | AggregatingMergeTree, `(…, principal, source)`                                                                                       | withholding: `groupBitmap` states and row counts                                                                                                         |
| `postings`, `term_df`                                | MergeTree `(…, term, level, doc_key8, content_version, chunk)`; SummingMergeTree `(…, term, level)`                                  | the lexical leg, filtered on the posting's access-group index as it scans                                                                                |
| `pair_postings`                                      | MergeTree, `postings`' key                                                                                                           | the lexical leg's pair reads, to a limit ([the lexical leg](#the-lexical-leg))                                                                           |
| `chunk_terms`                                        | MergeTree, `(content_version, org_id, ns_id, doc_key, chunk)`                                                                        | completion, by key                                                                                                                                       |
| `term_changes`                                       | ReplacingMergeTree, `(…, term)`, written by a view on `term_df`                                                                      | the term statistics refresh, an hour at a time                                                                                                           |
| `access_groups`, `access_members`                    | ReplacingMergeTree, `(…, access_group, bucket)` and `(…, access_group, principal)`                                                   | the head check, joined on the candidates' groups and the caller's principals                                                                             |
| `sync_entries`                                       | ReplacingMergeTree, `(…, source_id, consumer, scope, map, entry)`                                                                    | a source's sync cursor entries, one row per map and entry                                                                                                |
| `embed_queue`                                        | ReplacingMergeTree, `(org_id, ins_time, ns_id, doc_key, content_version, chunk, model)`                                              | the chunk versions waiting for a vector, each org's newest first                                                                                         |
| `metering`, `writer_epochs`                          | SummingMergeTree `(…, hour, metric)`; MergeTree `(…, writer_bucket, epoch)`                                                          | usage counts; a writer bucket's epochs                                                                                                                   |
| `held_keys`                                          | ReplacingMergeTree, `(…, doc_key, content_version, hold_no)`                                                                         | a held version's document key, wrapped under its hold's key                                                                                              |
| `document_blobs`                                     | ReplacingMergeTree(`created_at`), `(…, sha256, hold_no, part)`                                                                       | an original's sealed bytes, one row per part of at most 64 MiB, read back in `part` order                                                                |
| `pass_marks`, `hold_waits`, `pass_sets`              | ReplacingMergeTree `(…, pass)` and `(…, hold, erasure, doc_key)`; MergeTree `(…, run, kind, doc_key, content_version, head_version)` | the passes' watermarks and marks, the documents a step skipped under a hold, a pass run's keys and the restores' markers                                 |
| the cell's per-document tables of a content document | the cell table's engine, `(org_id, ns_id, …)` with `doc_key` for the address                                                         | through a join with the document's head                                                                                                                  |

The per-document tables are the datasets, discussion turns, parses, anchors, facets, links,
marks, derivations, held items, item links, address aliases and audit labels of a content
document (`census.CONTENT_MOVED`). Each keeps the cell table's columns, adds `doc_key` and
`content_version`, and seals a column that holds the document's text or a participant under
the document key: the sealed column takes the cell column's name with `_enc`, and no key or
skip index reads it. Four of the five that carry removals on the cell (`document_facets`,
`item_derivations`, `item_links` and `item_link_ends`, `label_scope.CARRYING_DERIVED`) leave
out `label_set_id` and `reach_removed`: a shard serves their rows only through their head,
which carries the label. A mark episode carries the label of the document version it
describes, which a later head at its address need not carry, so `document_marks` keeps
`label_set_id`, `reach_removed` and `withheld` (content migration `022_mark_labels.sql`),
and a read of a derived shadow's open marks serves a row only where the reader's label
condition admits its episode, as main's does (`shard_reads.served_open_term`). A table whose
key puts other columns ahead of `doc_key` indexes `doc_key` with a bloom filter, so a
document's rows are found without reading the namespace's range; no skip index reads the
document's address.
`discussion_turns.speaker_keys` holds a per-org keyed HMAC of each normalised speaker key,
plain, under its bloom filter index, so a speaker erasure finds its rows in SQL. Its
`person_keys` stay plain under their bloom filter too: they are keyed hashes already
(`keyed_hash.person_key`), and a speaker preview finds the turn maps that name a person with
`hasAny(person_keys, …)`. A facet's `value` holds the typed value, or a keyed HMAC of a text
value, which `value_enc` holds sealed. `chunk_terms.keys` holds one of each of a chunk's
exact lookup keys under a subkey of the same key ([postings and term
counts](#postings-and-term-counts)).

A head's `state` is `live`, `superseded` once a later version replaced it, `deleted`,
`taken_back` once its writer took it back, which leaves the document with no head,
`withdrawn` when it closes a batch that did not land, or `erased` ([content
writers](content-writers.md#epochs)).

Hidden passages are per chunk: `segments`, `postings` and `vectors` carry the chunk's
`hidden` flag and `hidden_passage`, the passage's id (the first 8 bytes of the SHA-256 of
the passage, 0 for none), and a head's `hidden_visible` lists the passages a person showed.
`vector_codes` carries neither: rescoring reads them from `vectors`.

`document_blobs` holds originals, sealed: an upload, at most 64 MiB and so one row, under
its namespace's source-0 sealing subkey (`hold_no` 0), and a connector original a legal hold
fetched under that hold's key, as consecutive parts when it is larger. The namespace's
writer inserts them with the batch, so a move, backup, restore or erasure of the namespace
covers its originals with its other rows.

## Partitions and parts

`heads`, `segments`, `vectors`, `chunk_terms`, `vector_codes`, `postings`, `pair_postings`
and `access_principal_groups` are partitioned by `ns_id % 64`, which ClickHouse prunes for
`ns_id = X`, an `IN` list and a tuple `(org_id, ns_id) IN`, so a namespace's reads open only
its partition's parts. `document_blobs` takes the same partition. `vector_codes_org` is
partitioned by `list % 64` instead, so an org list lives in one partition and a probe of it
opens that partition's parts alone, whichever namespaces hold its rows. `pass_sets` is
partitioned by run, so a finished run's keys leave by `DROP PARTITION`, which is not a
mutation; its 30-day TTL removes an abandoned run's. A masking run that handed its keys to
the daily step keeps its partition, with its `handed` row, until that step drops it, or the
TTL does on a shard whose step failed for longer than it allows ([the daily
step](#the-daily-step)). Its partition 0 holds the restores' markers, which neither a
`DROP PARTITION` nor the TTL removes: they leave with their namespace's drop ([the masking
pass](#the-masking-pass)). `term_changes` is partitioned by hour, so an hour the term
statistics refresh has copied leaves by `DROP PARTITION` too. Every other table is
unpartitioned. No table has a projection.

`heads`, `vectors` and `chunk_terms` write compact parts (`min_bytes_for_wide_part` above
any part they merge), so a key's check, a candidate's rescoring or its completion reads one
range of each part, and set `enable_block_number_column` and `enable_block_offset_column`:
a delete run with `lightweight_delete_mode = 'lightweight_update_force'` writes a patch
part, which reads apply and merges fold in, instead of rewriting a compact part whole.
`heads` uses granularity 256 and 4 KiB compression blocks; `vectors` and `chunk_terms`
granularity 8, so a candidate's keyed read is one small granule. `postings` use granularity
2,048 and 4 KiB compression blocks: on the lexical leg's statements finer granules read
fewer rows but cost more CPU a granule, and 2,048 costs less CPU than 1,024.
`pair_postings` use granularity 256 with the same blocks: a pair is read to a limit of a few
thousand rows a namespace, and the rows of a granule past that limit are read for nothing.

`segments`, `vectors` and `chunk_terms` lead their keys with `content_version`, which rises
with the batches that write it, so a merged part holds a run of versions and a key falls in
the range of about one part. With the document leading, every merged part spans the
namespace's documents, and a key brackets nearly every part. A version's segments are
inserted once, by its batch, and never rewritten: a person showing a hidden passage writes a
head row. A version's rows share the prefix `(content_version, org_id, ns_id, doc_key)`
whichever batch inserted them, so a statement on `segments`, `vectors` or `chunk_terms`
names the versions it reads or deletes, and finds every part that holds them: vectors
embedded a batch later land in the next part, whose range overlaps by those. A bulk insert
(a move, a restore) inserts in `content_version` order, so the target's parts stay in write
order too. A candidate's read of `vectors` is one range of its 8-row granule, and of the
granule before it too when its version's rows start a granule: a granule's range closes on
the next mark's key. A statement that names only `(org_id, ns_id)` reads every part of its
partition. `heads` keeps the document after `(org_id, ns_id)`: it is also read by document
alone, and the head rows a version gets later (its supersession, a metadata change, its
erasure) carry its old version, so its parts would not stay in write order.

`hold_waits` has no TTL: a done row's keys are read first and every version of each is
deleted by those keys, so `FINAL` never shows an older waiting version. A delete whose
subquery reads the table `FINAL` can leave the older version: the subquery is read again
while the delete applies, after the done version's part lost its row.

## Settings

Every table sets `primary_key_lazy_load = 0`, so a part's primary index is in memory once
the part is loaded, and leaves `prewarm_mark_cache` at its default, off: marks load as reads
need them, so the mark cache holds those of the namespaces in use, not every part's. No
table sets `cache_populated_by_fetch`: the writer service writes its new and merged parts
through its cache, and the search service caches parts as searches read them ([warehouse
services](content-directory.md#warehouse-services)). Merges stop at 4 GiB
(`max_bytes_to_merge_at_max_space_in_pool`), so a merge's new and source parts fit the
cache's headroom. `heads` stops at 8 GiB: a cold head check reads a granule in every part
whose range brackets its key, and every heads part spans every document, so a full shard's
partition keeps to a few big parts. `postings` and `pair_postings` stop at 128 GiB, so a
full shard's partition keeps to about 16 parts of postings and 19 of pairs: the lexical leg
reads a range of each term in every part, and its cost follows the ranges it reads. `heads`
and `vectors` set `merge_max_bytes_to_prewarm_cache` to their ceiling and
`merge_total_max_bytes_to_prewarm_cache` to six merges at it (48 GiB and 24 GiB), so the
writer service caches the compact parts it merges.

Every replica that loads a table's parts, writer and search alike, holds their primary
index, and the hourly masking delete reads every part of its namespace's partition, so lazy
loading would not make it smaller. The index holds one entry a granule, of the key's leading
columns up to the first whose value changes at 90% or more of a part's granules
(`primary_key_ratio_of_unique_prefix_values_to_skip_suffix_columns`, 0.9 by default). In
`postings` and `pair_postings` that is 24 B for `(org_id, ns_id, term)`, 34 B where a common
term's rows span granules and the entry keeps `level` and `doc_key8` too, and 46 B, the
whole key, where `doc_key8` repeats across granules as well. At granularity 256 a 24 B entry
is about 0.094 B a pair row, eight times a posting's at 2,048. At 123 pairs and 74 postings
a chunk, a full shard of a billion chunks holds about 11.5 GB of `pair_postings` index at
24 B, 16 GB at 34 B and 22 GB at 46 B, against 0.9 GB, 1.2 GB and 1.7 GB of `postings`
index, which [the warehouse's
sizing](../operations/cell-administration.md#size-a-content-warehouses-services) counts.

Each table sets `number_of_free_entries_in_pool_to_lower_max_size_of_merge` to the writer
service's merge pool entries less `MERGES_AT_CEILING` (6), and at least 0, so ClickHouse
lowers the largest merge once fewer entries are free and about six merges run at the ceiling
at once. The migration files write it as `{free_entries_to_lower_merges}`, which the runner
fills in from `system.metrics` `BackgroundMergesAndMutationsPoolSize`: the task count
ClickHouse checks the setting against, which `system.server_settings` overstates where the
server lowered its pool. ClickHouse checks the figure only at `CREATE` and `ALTER`, so a
table keeps the figure of the pool it was made on. Every run of the runner therefore sets it
again on each table whose figure differs (`content_migrate.set_figure`), before it applies a
file: a run after the writer service is resized or replaced brings every table to the new
pool.

## Access groups

A namespace's writer interns each distinct (source, access list) as an access group
(`server/knowledge/domain/access_groups.py`). Its id is the first 16 bytes of the SHA-256 of
(`ns_id`, source id, the list's stored form less the time it was read,
`access_groups.stored_form`), kept in a `FixedString(16)`: every bucket and process that
interns one list makes one id and one set of `access_members` rows, which ReplacingMergeTree
keeps once, and a collision at 10^9 groups of a namespace is below 10^-20. A worker uploads
a copy again with its list read anew; the list names the same group, and the copy's head
keeps the time (`access_checked_at`), which admission puts back on the group's list
(`access_groups.copy_list`), so each copy is judged by its own read. Each writer bucket
keeps its own `access_groups` row for a group with a dense 32-bit index from the bucket's
range, `(bucket % 64) << 26` plus a sequence. A shard holds at most 64 consecutive buckets
of a namespace, so two buckets of one slice never share a range, and an index depends on its
bucket number alone, so a split keeps every index. A writer that takes a bucket's lease
reads the bucket's largest index on the shard (`access_groups.largest_index`), before it
closes a batch the holder before it left open, and interns above it; a batch whose new
groups would pass the bucket's 2^26 indexes is refused whole (`IndexesExhausted`). The
sequence is cumulative: a deleted group's index comes back only when it was the bucket's
largest, after the pass that deleted the group rebuilt the bitmaps under the bucket's lease.

A group's members are the principals its list names, each the first 16 bytes of the SHA-256
of a key: `e:<email>` and `d:<domain>` as `access_list.key_spelling` spells them;
`g:<source>:<group>` for an upstream group, written under both the list's source and the org
identity source, since a namespace admin may switch the source's `group_evidence` after the
list is interned and main reads the evidence it declares at check time; `owner:<owner>` for
the list's owning account, spelled as an email is; and `anyone`. Both sides of the join are
spelled in Python, as main's check compares: it intersects Python-lowered addresses, and its
directory ties a list's owner to a person only by an ASCII-case match of the person's handle
or of one of their addresses, so a non-ASCII entry needs no bucket key (main's `access_keys`
carry such buckets because ClickHouse, not Python, spells those keys). A list's domain and
`anyone` rows are `fetch_only` when the list is shared org-wide or by link, whatever its
source's `discover_org_wide`: a fetch by address counts them, and search and listing only
for a source that sets the option when they read (`access_sql`'s `shown`). The class of a
list stored with none also depends on whether the source's writer classes its lists
(`source_access.classifies`: a worker source's `anyone` is a link, any other source's is
public), but a source's credential mode is fixed when it is created and the source id is
part of the group id, so each group still has one set of member rows. An unread list's group
has no members.

In an ordinary namespace, direct writes and uploads are group 0 (16 zero bytes, the nil
source) and each connector source has a namespace-wide group (`namespace_wide = 1`) with no
member rows; both pass for every reader of the namespace. A mirror namespace has neither, so
a mirrored head with no group, or with an unread list, admits nobody. A permission change
writes a new head row for the same content version with the new group: the version's
segments and vectors stay, its code rows and postings are inserted again under the new
group's index, and the masking pass deletes its postings under the old index. A new read of
an unchanged list also writes a new head row, with the new `access_checked_at` under the
same group and index, and inserts nothing else again: a head left at the older time is
judged by the older read's age.

The head check's access term (`access_groups.access_sql`) passes a head whose group, in the
caller's org and namespaces, has a member row naming one of the caller's principals, or is a
namespace-wide group of an ordinary namespace. The statement sends principals, never groups,
and joins `access_members` on its candidates' groups, since a reader of a namespace of
per-file shares may read tens of millions of groups. A reader in thousands of upstream
groups has more principals than one form field holds, so they are bound in as many
parameters as they need (`ch_params.one_of`). The term only narrows: a mirrored copy's list
is judged by main's check (`ReadPlan.admits`, through `access_scope.mirror_admitted`), with
the plan's group evidence read on every call, its `discoverable` rule for search and
listing, and no admission kept; a copy of a source whose evidence is its permission feed
needs the source's feed row to hold ([permission
feeds](document-sources.md#permission-feeds)). That is main's `check` less its `confirm` and
its `acl_stale` count, which the served path adds: a copy whose source sets a recheck age
and whose listing (or feed) is past it is asked of its source, and withheld where it cannot
be asked, before it is served (`ReadPlan.confirm`), and under `keeps_stale` a copy refused
only for the age of its evidence is counted withheld as `acl_stale`
(`ReadPlan.stale_counted`). A caller's principals match every list main's check admits it
to, so the narrowing loses no row. A person's principals are their verified addresses, the
owner keys of their login handle and of each address, which are the spellings main's
directory maps to them as a list's owner, and every upstream group whose current membership
row names one of their addresses (`group_members.groups_naming`, read by member through the
bloom filter index on the members' compared spelling, past every committed write, and not
capped at `knowledge_identity_max_groups_per_reader`). They are kept per reader while the
grant fence holds and the org's grant and group marks have not moved, for
`grant_cache_ttl_seconds` at most and within a byte bound, since a reader's groups choose a
set's size; a stale set admits no row on its own, since main's check decides every mirrored
copy and an ordinary namespace's groups name no principal. A bot reads as the emails and
groups its sources map it to, and a caller with no person as `anyone`. An interned list
never changes, so lists are kept by group id.

What a request withholds is `copy_freshness.withheld`'s answer turned into terms on the
head's own address and tags (`access_groups.withheld_sql`), the predicates of
`Withheld.hides_address`: a copy address of a withheld source by the source id it names, or
any copy address where the stamps were not read; any other address carrying a withheld
`source:<name>` tag, or any `source:` tag where the withhold cards were not read. The
withheld pairs and tags take as many parameters as a form field's size needs, as main's do.
The namespaces the request's audience cut, and their derived shadows, leave its scope, as
main's `hides_address` cuts them, and a strict caller is refused where main's strict `kept`
refuses (`Withheld.refuses`); the documents' tags are the heads' own, read by the
statement that applies them. The vector leg may subtract the `ALL` bitmap rows of the
withheld copy sources (`AccessScope.withheld_sources`), which only saves reads.

A compaction pass deletes a group with its members only when it found no head row of any
state referencing it at two passes at least a day apart: the first records the groups it
finds unreferenced (`access_groups.unreferenced_now`) as `pass_sets` rows of kind
`access_group`, and the next returns those still held and still unreferenced
(`access_groups.unreferenced`). A batch inserts the group and member rows of every group it
references, stored or not, so a batch that lands after a deletion restores them.

## Bitmaps

`access_principal_groups` keeps, for each (principal, source), a `groupBitmap` of the
access-group indexes that name it and a count of the code rows under them
(`access_groups.bitmap_entries`): a member principal's own row under source 0, or under the
group's source for a `fetch_only` member; principal 0's row of a source for its
namespace-wide groups, group 0 in an ordinary namespace and each connector source's own; and
the `ALL` row of a source for every group the source interned. A batch inserts the bitmap
rows of every group it interns, stored or not, since a bitmap OR is idempotent, each with
the number of code rows the same batch inserts under its indexes
(`access_groups.bitmap_rows`), so a group inserted again only to keep it adds none. A row
inserted twice counts its rows twice, so a count is an upper bound. A client sends no
aggregate state: a row carries its indexes in `indexes`, an `EPHEMERAL` column that
`groups`' default folds into the bitmap, and the batch log carries them so.

An aggregate bitmap drops no index. After the compaction pass deletes a group, under the
writer leases it holds and before it releases them, it calls `vector_codes.rebuild_bitmaps`:
every row holding one of the deleted indexes is deleted and inserted again from the groups
the namespace keeps and their members, with its count from one read of the namespace's code
rows by group index, and a row no group names any more is not inserted. A take that issues
one of those indexes again finds no bitmap holding it. The delete is the housekeeping path
`knowledge.bitmap_rebuild` ([governance journal](../reference/governance-journal.md)).

## Statements

Every statement sent to a shard joins `placement` or reads heads, holds, access groups or
the rows a check or a pass relies on, so each runs with `ch.decision_settings()`, which
turns the query condition cache off, and under sequential consistency. The shard's client
(`ch.ContentShardClient`) sets both as client settings when it connects, and puts them over
each statement's own settings and its traffic class's (`LOOM_CH_SETTINGS_BY_TRAFFIC_CLASS`),
which the driver would otherwise send in their place. So every statement and insert sent
through it carries them, and none can be sent without them
(`tests/unit/test_content_statement_settings.py`).

Only these reads send `ch.SHARD_KEYED_READ` as well: the read of the stored vectors a batch
codes again (`vector_codes.vectors_of`), the reads of the lists and members of the groups it
interns again for them (`access_groups.stored_groups`), the read of a slice's marks a
training makes (`vector_codes.marks`), a search's read of its slices' plan and its rescoring
([the vector leg](#the-vector-leg)), and the reads by address ([get, list and
grep](#get-list-and-grep), [heads by address](#heads-by-address)). The settings are 64 KiB
cache segments and reads, one read task a key and the I/O pool's streams, so a miss reads
only its keys' blocks, a granule in each part whose range brackets a key. Every other
statement keeps the defaults, which read long ranges in fewer requests: other reads by key,
and the recall check's scans ([the recall check](#the-recall-check)).

## Sealing

A shard holds a document's text sealed: `segments.enc`, the head's metadata `enc`, the
parses, the text and participant columns of `discussion_turns`, and the facet values and
anchors that carry text (`server/knowledge/domain/content_seal.py`). Each sealed value is
AES-256-GCM over compressed JSON under the version's document key, with associated data
naming its table and column, `(org_id, ns_id, doc_key, content_version)` and the rest of its
row's key (a segment's chunk, a facet item's field and value, a turn's revision), each part
prefixed by its length, so a value copied to another column, row, namespace or org does not
open. The head stores the document key wrapped by AES key wrap under its source key's wrap
subkey, 40 bytes, with the source key's `key_no`; the source keys are in Postgres ([storage
authority](storage-authority.md#content-shard-keys)).

A per-document row a write or a carry brings (`content_batch.PER_DOCUMENT`) names each
sealed column plain, under its `_enc` name, and its writer seals it under the version's
document key at the row's place (`content_batch.seal_carried`), so the batch log holds it
sealed too. A column keyed by an HMAC, a turn's `speaker_keys` or a text facet's value,
comes from the caller as it is stored. A chunk's keys reach the writer plain with its
segment, and the writer hashes them for its `chunk_terms` row under a subkey of the org's
speaker key, which its batch reads in its key statement when a chunk holds keys.

A reader reads the source keys its heads name by number in one Postgres statement, a deleted
key an active legal hold keeps included, unwraps each document key it needs and opens the
rows, holding the keys for that request alone. A version whose source key the statement does
not return opens through the `held_keys` row a document hold keeps of it
(`shard_holds.held_document_keys`, [holds on content
shards](legal-holds.md#holds-on-content-shards)), or its rows answer as missing. A key wrap
or a tag that does not check is an internal error, logged without key or content.

The vectors of record, their codes and the centres are plaintext, since ClickHouse computes
their distances in the search statement; the erasure passes remove them as they remove
postings. `discussion_turns.speaker_keys` holds HMAC-SHA-256 values under the org's speaker
key, so a speaker erasure finds its turns with `hasAny`, and the same person in another org
matches nothing. `chunk_terms.keys` holds a chunk's keys the same way, under a subkey of
that key.

## Segments

A shard stores a document's text once, in `segments`: one row per chunk, holding the chunk's
segment, the text its window adds (`server/knowledge/domain/segments.py`). The chunkers cut
the windows as they do on the cell, and the segments tile the text from offset 0 with no gap
and no overlap: segment 0 runs from 0 to window 1's start, segment i from window i's start
to window i + 1's start, and the last to the end of the text. So the text is the segments
joined in chunk order, and text no window holds, such as a heading line or a preamble, is in
the segment before it. A row keeps plain its window's `window_start` and `window_end`, in
characters, `window_end` exclusive, where its segment ends (`text_end`), its version's
`chunk_count`, and its chunk's `hidden`, `hidden_reason` and `hidden_passage`, so a read
picks the segments a window reaches into, sizes a version's text by its last segment's end,
knows when it holds all of a version, and leaves out hidden chunks, without opening any. The
last window's end does not size the text: a heading tail sits past it, in the last segment.
Text no window holds is marked by no chunk, so a read of a whole version cuts hidden text by
the document's hidden passages, which ride the sealed payload instead: each passage's hash,
reason, place and offsets in the text, kept by the segment it starts in. A write passes them
with the chunks' marks, and a chunk marked with a passage they lack is refused. Chunk i's
window is rebuilt from segment i and the segments after it that start before its end, and
embedded under the context its chunker gave it (`chunking.window_context`): the characters
the write embedded, so the embedding input's digest is the same. Each segment's sealed
payload holds its chunk's context, so the [embedding drain](#the-embedding-drain) rebuilds a
chunk's input from the rows its window reaches alone (`segments.reach`,
`segments.stored_input`).

`enc` holds raw bytes: a 12-byte nonce, then AES-256-GCM, at the segment's place, over the
zlib-compressed JSON of the segment's text, its heading path, the heading's level and its
index among the document's sections (`Chunk.section_depth` and `section_idx`), whether its
section is noise (`section_value.is_noise`), its speakers, the spans of marker lines its
windows read as spaces, the hidden passages that start in it and its chunk's embedding
context, each left out when empty or false (`content_seal.seal_bytes`). The payload also
holds the chunk's exact lookup keys, so a restore and a hidden-text recheck can index them
again. A segment takes 28 bytes over its compressed JSON. Each segment carries its own
heading path, level and index, so one opens without the segments before it, and an outline
groups the chunks into main's sections: by path and index, each at its heading's level
(`chunking.outline`). An extracted file's block holds its path's length as its level and
index 0, as its chunk row records them. The cutover copy reads all three from main's chunk
metadata.

A document's shard is the one its writer bucket names: `content_directory.doc_bucket`, from
the first 8 bytes of its `doc_key`, big-endian, for its writer and its readers alike.
`shard_segments.versions_at` (`server/knowledge/store/shard_segments.py`) reads the versions
it is asked for in one statement on each shard that holds them, the shards concurrently: the
segments of each version, each row once, since every copy of a row holds the same bytes
([content writers](content-writers.md#the-batch), step 4), joined with the version's newest
head row and with the number of distinct chunks of the version the shard holds, all read by
their keys, the number from the key columns alone. It then reads the source keys those heads
name in one Postgres statement. Versions whose keys pass what one form field carries take as
many statements as their keys need (`ch_params.chunks`). A read of the preview alone takes
chunk 0 and the segments that start within the first `PREVIEW_BYTES` characters: a character
takes at least one byte, so they hold the preview's bytes. A read that asks for no segment
text takes chunk 0 alone. Only a read of the description, the change note or main's row
reads the head's sealed metadata, on chunk 0's row; every other read selects none. A version
the shard does not hold, whose newest head holds no wrapped key, whose source key was
deleted and which neither a legal hold's kept source key nor a document hold's `held_keys`
row opens, or whose rows are not each of its chunks once from 0 is left out, and its caller
answers it as missing, so one version a write left short does not fail the rest of a page. A
preview read leaves such a version out too: the number covers the rows it does not open. A
wrapped key or a segment that does not open is an internal error.

`shard_segments.text_at` answers `document_text.text_at`'s columns from that read, in its
shape: the text is the segments joined and the preview its first `PREVIEW_BYTES` bytes; the
description and change note are in the head's sealed metadata; `hidden_json` lists the
hidden passages the segments carry, as a write stores them (`hidden_text.spans_json`); and
`hidden_visible` and `hidden_reviewed` name the head's passages by hash, read from the
head's 64-bit passage ids through those passages, so a passage the text no longer holds is
left out. On request it also answers the rest of main's row that the sealed metadata holds
(`content_cutover.sealed_fields`).

## Postings and term counts

A version's `postings` and `pair_postings` rows and its `term_df` delta are built in
`server/knowledge/domain/content_postings.py`, by a writer's batch before it inserts the
head, a restore's included, and by the cutover copy, which recounts `term_df` whole instead
of adding a delta. The version's `chunk_terms` rows (the shard's table, not the cell's
`loom.chunk_terms`) hold the same terms by chunk.

A posting is one distinct term of one chunk version. A chunk is split into words as the
cell's postings split text (`loom.chunk_terms`): lower-cased, between ASCII whitespace and
punctuation other than `~`, and a term is a word of 3 to 128 bytes. The chunk's length
counts every word of its context and text. A term's id is the first 8 bytes of BLAKE2b over
its UTF-8, read big-endian, and never 0, which names the corpus row. A posting carries the
term's count in the chunk, the chunk's length, the version's access-group index, and the
chunk's `hidden` flag and passage as the chunk's marks give them with no passage shown; a
passage a person shows later is a head change and rewrites no posting. Each chunk with a
term also has one corpus posting: term 0, level 0, a count of 0 and the chunk's length. A
chunk that holds a held value's placeholder has no postings, as the cell indexes none, and
neither does a chunk with no text.

A posting's `level` is its BM25 term-frequency weight at a reference length of 200 words,
the tf and length factor without the term's IDF, quantized to 10 bits: 1,023 less the one
of 1,024 even steps of the weight's range that holds it, so a term's postings sort heaviest
first. It depends on its own chunk alone, so a posting never changes level as the
namespace grows. The reference length and the level count are part of the stored format,
not settings.

A posting names its chunk by `doc_key8`, the first 8 bytes of the document's 16-byte key
read big-endian as a `UInt64` (`content_postings.doc_key8`), with the content version and
the chunk; every other table keeps the full key `doc_key`. Integer order is the keys' byte
order, so a table keyed by the full key reads a posting's document as the range of keys that
start with those bytes (`content_postings.full_keys`), and a range of posting keys is the
range of full keys between them.

`pair_postings` holds a chunk's kept-term pairs, with the columns and key of `postings`
(`content_postings.posting_rows`). A pair is two adjacent terms in the chunk's words,
context then text, once the words that are no term are dropped: "the season of america"
pairs "the season" and "season america". Its id is the term id of the two terms joined by
one space, which no word holds, so no pair's id is a word's. A pair row is one distinct pair
of one chunk version, with the pair's count in the chunk, its level from that count and the
chunk's length as a term's, the version's access-group index and the chunk's `hidden` flag
and passage. A chunk with fewer than two terms has no pair, and neither does a chunk with no
postings; no corpus row is written. Pairs add nothing to `chunk_terms` or `term_df`: they
have no statistics, and the lexical leg reads them to a limit ([the lexical
leg](#the-lexical-leg)). Every path that carries `postings` carries `pair_postings` in the
same role and by the same document keys: the batch and its log, the cutover copy, a move, a
restore and the erasure passes.

`chunk_terms` holds one row a chunk version: the low 32 bits of each of its term ids
(`terms`), each term's count in the chunk at the same position (`tfs`) and the chunk's
length. Completion reads a candidate's row by its key to score the query terms its postings'
ranges did not reach. It is keyed, partitioned and deleted with its version as `vectors` is,
at the same granularity. Its `keys` hold the chunk's exact lookup keys (`Chunk.keys`: what
its blocks define or read, such as a SQL statement's objects or a TOML key path), each as
its HMAC-SHA-256 under a subkey of the org's speaker key (`content_seal.lookup_key_hmacs`),
never the key, which the chunk's segment holds sealed. The subkey's label is its own, so a
key spelled as a speaker key, such as `email:ann@example.com`, never matches that person's
turns. A bloom filter index over them, a block of 64 rows, finds the chunks that hold one of
a set of keys within a namespace's partition. A chunk that holds a held value's placeholder
keeps no keys, as the cell's chunk row keeps none, and a chunk with keys and no term takes a
row of no term and length 0, which no posting names, so no completion reads it and the
postings report does not count it. The rows go where the chunk's other rows go: in the batch
and its log, the cutover copy (from `loom.chunks.keys`), a move, a restore and the erasure
passes. Nothing backfills the column: no deployment writes a shard before the full-stop
upgrade that adds it, so every row a shard holds was written with its chunk's keys.

`term_df` sums signed counts per (term, level):

- `chunks`: the counted chunks that hold the term. A chunk counts when its document is
  namespace-wide (its access group's index is in the bitmap of the namespace's principal of
  all zero bytes), carries no label restriction, and the chunk has `hidden = 0`. A term's
  document frequency is the sum over its levels.
- `postings`: every posting, counted or not. It sizes the lexical leg's read and never
  enters a score.
- Term 0, level 0 is the corpus row, the count of the corpus postings: `chunks` counts the
  counted chunks that hold a term and `postings` holds their summed length, so N and the
  average length come from the same rows as the document frequencies.

A new version adds its postings and, when it counts, its chunks; an ended version subtracts
them; a head change that moves a version into or out of the counted set adds or subtracts
its chunks alone. A head row that shows a hidden passage changes no count. A mirror
namespace's documents all carry access lists, so it keeps posting counts alone, with no
chunk count and no corpus row: the lexical leg's read of it stays bounded and no score
depends on it, and a mirror leg scores with fixed corpus constants, as the cell's does. Each
delta is inserted with a deduplication token that names the namespace, the document, the
version and the change with its head version, so a retry within the table's deduplication
window adds nothing.

The statistics count fewer chunks than the cell's BM25 (`server/knowledge/app/bm25.py`),
which counts every chunk of a namespace that is not mirrored, hidden and labelled ones
included: where hidden or labelled documents are many, rankings differ slightly.

## The lexical leg

The leg plans a search once, from the scope's term statistics, and sends every shard the
same plan, of which each shard reads the namespaces it holds
(`server/knowledge/app/content_bm25.py`). The statistics come from the cell's rollup ([term
statistics](#term-statistics)) in one statement: the corpus rows of the scope's slices, each
a namespace's rows on one shard, and the rows of the query's terms. A search sums N, the
summed length and each term's document frequency over those slices, as the cell's BM25 sums
each namespace's, and scores the postings of every shard with those sums.

A term in more than `knowledge_content_lexical_df_share_cap` of the scope's counted chunks
draws no candidates: the leg reads none of its postings, and its IDF stays in the scope's
statistics. Each other term is read in each namespace of the scope to about
`knowledge_content_lexical_read_margin` × `knowledge_content_lexical_postings_per_term`
postings, the namespace's best by level, at a boundary of the namespace's own. The planner
sums the term's crossings over the namespace's slices into one curve: each slice's running
count at a level is exact at a kept level and just before one, and log-linear between them,
where the counts differ by less than twice. On that curve it finds the first level τ whose
running count reaches the target, and the share q of τ's postings the levels before τ leave
to read. Every shard that holds the namespace then reads the term's postings there at levels
before τ, and at τ those whose posting key is below `floor(q·2^64)`, all of τ when q is one:
one range of the `postings` key a (namespace, term), each namespace's level and key bound in
the shard's one statement. Posting keys are uniform hashes of the document key, so q takes
the same share of each slice's postings at τ, and the shards' reads together are the
namespace's best postings of the term in (level, key) order. No budget moves between
namespaces: a namespace's read depends on its own counts alone, so one whose weights run
lower keeps its budget, which one boundary over the whole scope would leave to the heavier
namespaces. A whole-org search reads up to about twice the budget a term in each namespace.

A namespace whose list of a term holds no more postings than the target reads it whole: the
(namespace, term) prefix of the key, no padding to another namespace's budget, and no rows
past the range's own edge granules. A search whose read of a term stopped at a namespace's τ
and q names that namespace: the knowledge entry of its coverage is `partial` with
`lexical_capped`, its `lexical` is `capped`, and its `namespaces` lists the cut namespaces
the caller reads. The planner knows them before any statement is sent, so naming them reads
nothing. A term the cap drops is not a cut.

The statistics trail the shards: a document's counts reach them when the refresh copies the
hour it was written in, about `knowledge_content_term_stats_interval_seconds` plus
`knowledge_content_term_stats_settle_s` after that hour ends, and later when the refresh is
behind. Until then a read uses the counts it finds, so its N, lengths and IDFs, and how far
into each term it reads, are those of the slices' last refresh. A list the counts hold
within the target is read whole, so a posting written into it since is read too, however far
the list grew; a longer list stops at the τ and q of its counts, so what was written since
past them waits for the refresh. A term the statistics hold no postings of in a namespace,
written since its slices' last refresh or in none of them, is read on each shard that holds
the namespace to the target, its best postings in (level, key) order, in one branch for all
such reads of the shard, each read to the largest of their targets, whose bitmap check names
their namespaces alone; a term no namespace holds takes the IDF of a term no chunk holds. So
a word that only new documents hold is found from their first search.

The query's kept-term pairs are a second source of candidates: its words split and paired as
a writer pairs a chunk's, each pair once (`content_bm25.query_pairs`). Pairs have no
statistics, so no read of one can stop at a boundary: each (namespace, pair) is a scan of
its own of `pair_postings`, its best rows in (level, key) order to a limit, which the server
reads in order a granule at a time and stops. It reads its limit and a few granules past it
in each part, the blocks in flight when the limit is reached, however long the pair's list.
On a shard that owns part of a spread namespace's keys, the scan reads that key range alone,
which the key's index finds within each level, so its limit counts the rows the shard
serves. The limit counts the rows read, as a word's boundary does, and the scan keeps those
the caller reads.

Pairs recover the chunks a cut read of a term misses, so the plan gives them to the
namespaces where the words' reads at their whole target are cut (a term the statistics hold
no postings of counts as read whole): the namespace with the most cut reads first, then the
one with the most counted chunks, each all the query's pairs before the next takes any, and
a namespace whose terms are all read whole reads none. A shard's statement holds at most
`knowledge_content_lexical_pair_reads` such scans, so a namespace takes as many pairs as the
fullest of its shards has room for, those whose rarer term is rarest first, then those whose
commoner term is; at 0 the plan reads none. The pair reads take the room the words leave in
the statement's budget ([the statement's size](#the-statements-size)): a long query or a
definition of many names takes pair reads away, and pair reads never cost the statement its
answer. The setting allows 12 and reads 6 by default.

The pairs read within the words' budget. With u terms read and p pairs read in a namespace,
every target there, a term's or a pair's, is u / (u + p) of the words' target, and a pair's
limit on each of the namespace's shards is its target over their number, so the plan's
targets with the pairs sum to its targets without them. A query with no term read reads no
pair. N, the lengths and the IDFs stay the words'. A pair row's weight in the shard's score
takes an IDF from the pair's rows the shard read, counted as N counts chunks: the visible
rows of namespace-wide groups. A labelled document's rows count too, and a chunk's under an
old group index until the masking pass deletes them, since the statement reads no head. A
pair whose scans on the shard all stopped short of their limits was read whole: its document
frequency is that count, against the shard's counted chunks of the namespaces that read the
pair, which the plan takes from the corpus rows the statistics read. A pair whose scan
reached its limit in a namespace takes its rarer term's document frequency in the scope, an
upper bound on the pair's, against the scope's N, and never less than the rows counted, as
the statistics count nothing written since their refresh; so does a pair whose count is not
below those chunks, which then trail the rows (none yet, or fewer than written since).
Completion and the final order are the words' alone: no pair id reaches completion's IDFs,
so a pair changes which chunks are candidates, not how a candidate scores.

A caller who can read a share of a namespace below
`knowledge_content_lexical_widen_below_share` reads that setting over its share times as
many of the namespace's postings, at most `knowledge_content_lexical_widen_max` times; a
namespace whose bitmaps count none of its rows reads the most. The share is the namespace's
own, so a narrow reader of one namespace widens there alone.

The leg is an arm of the shard's candidate statement ([a content search](#a-content-search),
`content_search.lexical_sql`), which reads the plan's range of each (namespace, term) of the
namespaces the shard holds in one scan, and each term read to the target in one branch. The
terms read whole, most of a scope's reads, are grouped by the set of namespaces that read
each whole, one condition a group, the terms and the namespaces of each group elements of
two bound arrays of arrays; a group's condition selects the granules a condition a term
would. Each read cut at a level is one range, its values elements of bound arrays, so the
statement binds as many values whatever its terms and namespaces. It keeps each posting
whose access-group index the caller's readable bitmap of its namespace holds, the bitmap the
statement computes once for both legs ([the vector leg](#the-vector-leg)), sums its BM25
terms per chunk version and group index, and keeps the best C:
`knowledge_content_lexical_completion_one_namespace` for a search of one namespace,
`knowledge_content_lexical_completion_more_namespaces` for one of more. After a permission
change a chunk can sit under two group indexes until the old group's postings are deleted: a
caller who reads both gets it twice with one score, and the search keeps one. The page's
head check refuses a posting whose version ended or whose group is not its head's, and the
masking pass's daily step deletes an ended version's postings within a compaction interval
([the daily step](#the-daily-step)).

The server's time to plan the statement grows faster than its ranges, so a statement holds
at most `knowledge_content_lexical_cut_ranges` ranges of reads cut at a level: 64 by
default, a range each for eight namespaces of eight cut terms, and at most 128. Past them,
cut reads of one term on the shard share a range. Each term starts with one range of
all its cut reads in (level, key) order, and the range whose namespaces would read the most
levels past their own cut-off is split where its two parts read the fewest, until the
statement holds its ranges; a query of more cut terms than those keeps a range a term. Each
cut-off counts as its level plus its key's share of that level, so cut-offs in one level are
apart too. A shared range reads each of its namespaces to the deepest cut-off among them and
keeps, as it scans, only the postings before the namespace's own, so the leg's candidates do
not change. A range of one (namespace, term) reads the namespace's target and at most a
granule either side; a shared range reads, besides, each of its namespaces' postings between
the namespace's cut-off and the range's deepest.

### The statement's size

A shard's candidate statement is one HTTP request, and the shard's server refuses it past
any of four limits: the nodes of its syntax tree (`max_ast_elements`, 50,000 by default),
the bytes of its text (`max_query_size`, 262,144), the request's form fields, one a bound
value or a setting (`http_max_fields`, 1,000), and the bytes of one field
(`http_max_field_value_size`, 128 KiB). The server counts the nodes as it parses, so the
plan counts them from the parts that grow the tree: the namespaces, with a withheld copy
source or not, the lexical leg, which a plan that reads any term puts in every shard's
statement and one that reads none leaves out, the cut ranges, each counted as one that
several namespaces share when its reads allow it, the groups of terms read whole, the reads
to a limit and the pair reads, each a constant count measured on ClickHouse 26.9. It keeps
that count under 90% of the limit (`content_postings.STATEMENT_NODES`), and tests hold it at
or above the count `EXPLAIN AST` gives from one namespace to 240, and to 320 with no term
read. The other three limits are exact on the statement built, so the search measures them
there (`content_search.statement_sizes`): its text under 90% of `max_query_size`, its values
and settings under 900, and each value, as the client renders it, within
`ch_params.FIELD_BYTES`, the bound every bound list takes.

The plan admits the query's terms and a glossary definition's names' terms rarest first,
fewest counted chunks first and the query's order between equals, at the cut-ranges setting
in force. A term that would pass a shard's count is dropped and the commoner terms are still
tried, so a later term never displaces an earlier one and a commoner one whose reads add
less may still be read. The pair reads take the room the terms leave. Then, while a shard's
built statement passes a measured limit, the search admits in the same way the terms the
statements hold with no pair read, and plans again with the others dropped, so the pair
reads take the room and the share of each target the kept terms leave, and stay when the
statements hold them. It builds no statement a term for that. From the statement of every
term, measured once, it takes away what the terms add: the elements of each value that grows
with them, their ranges' conditions and the bitmap check of the namespaces read to a limit
(`content_search.words_part`). It then adds what each admitted term's reads add, counted
from the reads where the built statement puts them (`content_search.WordSizes`). What the
statement's shape leaves open until it is built, such as which ranges short of the setting's
several namespaces share, is counted at its most, and a part the count leaves out, such as a
definition's names, keeps its size with every term, which fewer terms never pass. So each
shard's statement, built once more, holds the limits; should one still pass one, the
commonest kept term is dropped until it holds. A dropped term is handled as a term over the
cap is: the leg reads none of its postings and its IDF stays in the statistics, so the leg's
candidates are those of the plan with the dropped terms over the cap. The search's ledger
row counts the dropped terms, the query's and a definition's names', in
`out_lexical_words_dropped` and names the limit that bound first, `ast`, `text`, `fields` or
`value`, in `out_lexical_words_limit`. A shard whose vector leg alone passes the count, or
whose statement passes a measured limit with no term read, is sent none, as dropping terms
cannot bring it under: its part of the answer is lost and named in the coverage as a shard
the candidate stage's cut-off left unanswered, and the other shards answer. So is a shard
whose vector leg fits but not beside the lexical leg, once the other shards read terms; with
no other shard, the plan reads none and the shard is sent its vector leg.

Over one namespace with no cut read, a query of 1,000 words keeps every one: the terms read
whole are one condition and those read to a limit one branch. With every word cut there,
each is a range of its own, and the plan keeps about 860. Over 240 namespaces, each
withholding a copy source, with each word cut in four namespaces of five and read to a limit
in the fifth, five words beside a definition's twelve names' words are all read with twelve
pair reads at the default 64 ranges; at the cap of 128 the count holds the rarest word alone
with two pair reads. A query of 1,000 such words keeps about 20 of its rarest at 64 ranges,
beside a definition's names' words.

## Term statistics

`loom.content_term_stats`, on the cell's ClickHouse and never on a shard, holds each slice's
corpus row and term counts: per (org id, term, namespace id, shard), the term's counted
chunks, its postings and its crossings, as `term_df` sums them (`stats_sql` in
`server/knowledge/store/content_postings.py`). It holds term ids and counts, no text, and
carries the org and namespace names, so an org's deletion takes its rows, and the masking
pass deletes those of a namespace an erasure dropped ([the masking
pass](#the-masking-pass)). It is not partitioned by org: a partition per org holds parts no
merge joins with another org's ([partitioning](clickhouse.md#partitioning-and-ttl)), and a
read leads its key with the org id either way.

Each shard's materialized view on `term_df` writes every term an insert counts into
`term_changes`, by the hour the insert landed in, so the recount and a move's rebuild feed
it as a writer does. Each `term_df` insert goes through `shard_writes.insert`, which pins
`deduplicate_blocks_in_dependent_materialized_views = 1` (`mirrored_insert_settings`), so a
retried delta adds no `term_changes` row twice within an hour, whatever the server's profile
or `compatibility` level says. A retry in a later hour adds its terms to that hour, which
the refresh reads again and writes with the same counts. The `content_term_stats` worker
runs under the Postgres authority every `knowledge_content_term_stats_interval_seconds`
(`server/knowledge/app/content_term_stats.py`), on each shard's writer service ([warehouse
services](content-directory.md#warehouse-services)), since it carries and drops the hours
its reads decide. A pass takes the shards in rounds, each shard's turn its oldest hour that
ended `knowledge_content_term_stats_settle_s` ago, and each turn an even share of the
`knowledge_content_term_stats_pass_seconds` the pass has left. A turn walks the hour's
changed (namespace, term) keys in key order, a page at a time. One shard statement picks the
page and returns each key's counts from `term_df`, with the namespace's names while its
`placement` row is `active`, and one insert writes the page's rows of `active` namespaces,
each namespace's corpus row among them. A term `term_df` no longer counts is written as
deleted, which `FINAL` leaves out. A corpus row never is, even for a slice that counts no
chunk (a mirror, or a namespace whose documents all carry access lists), so the slice's
stamp still moves. Right after the insert the refresh reads the page's `placement` rows
again and deletes the rows it wrote of a slice whose namespace left `active` meanwhile. Then
the turn drops the hour's partition, once it has carried on what the hour still owes: the
keys after its last page, when its share ran out, to a partition one second on, which the
next turn reads first, and the keys of an org that takes no work, to the current hour, so
they are read again an hour on and no other namespace of the hour is written again. A pass
that runs out of time with hours left is followed by the next one after
`knowledge_content_term_stats_behind_interval_seconds`, even when a shard's turn failed in
it: that shard sits out the rest of the pass and holds back no other. A rewrite reads the
current counts, so a page read again writes the same rows.

A slice's stamp is the write time of its corpus row, which every insert that writes the
slice's terms writes too, so a reader sees the stamp move with them. A process keeps each
scope's statistics, each term's merged over each namespace's slices, keyed by the org and
the scope's slices, with the stamps it read, and serves them for
`knowledge_bm25_corpus_ttl_s` after that read, whatever the refresh wrote since: an entry is
at most that much older than the rollup. A read that finds the same stamps adds its terms to
the entry while the entry stays within the cache's bound, about 40 MB a process, and
otherwise replaces it, as one that finds another stamp does. An entry weighs its namespaces
times its terms, and one past the bound alone, a whole org's read of many terms, is not
kept. The cache only spares reads: a miss, or a term the entry lacks, reads the rollup, and
the merge of a wide scope's slices runs off the event loop.

A deleted row stays as its key's last version until a merge with cleanup, which ClickHouse
keeps experimental and Loom does not turn on. So the table keeps a row for every term a
slice ever counted, and grows with the distinct terms its slices ever held rather than with
what they hold now: a namespace whose documents churn, most of all one with ID-like tokens,
adds a deleted row for each word that leaves it. A deleted row holds the key and no counts,
about 13 bytes compressed against about 19 for a live row of a rare term. A read takes only
the query's terms by key, so it meets a deleted row only of a slice that once held one of
them. A slice's rows leave with it: a namespace's erasure deletes them
(`term_aggregates.delete`), and an org's deletion takes them. No refresh writes a slice that
is not `active`, and a refresh that read it before deletes what it wrote. The content drop
step, which the erasure census names `content.drop` and no code runs yet, must also delete
an old `ns_id`'s rows once its `placement` row left `active`. Until the shards drop an
erased namespace, its `term_df` keeps its counts, and the rollup can copy them again.

## The daily recount

A delta retried past the deduplication window, or never sent, leaves `term_df` off. A path
that can leave one so (a writer that recovers from a crash or an `outcome_unknown` batch, an
erasure step that retries, an erasure that writes heads with no count correction) marks the
namespace with a `pass_marks` row of pass `recount`
(`server/knowledge/store/content_postings.py`, `mark_recount`).

The `content_recount` worker runs under the Postgres authority, every
`knowledge_content_recount_interval_seconds` and at start when a serving shard holds a mark
of an org that takes work, a pass running up to `knowledge_content_recount_pass_seconds`
(`server/knowledge/app/content_recount.py`), on each shard's writer service
([warehouse services](content-directory.md#warehouse-services)), since it writes the
corrections its reads decide. The start check reads every serving shard side by side, each
for at most half the check's 30 s bound, so a shard that does not answer hides no other
shard's mark. A pass reads the marks of `active` namespaces whose org takes work and
recounts each in steps, but leaves the mark of a namespace a
[split](#a-namespace-larger-than-a-shard) moved buckets off the shard until its drop, since
the split took those buckets out of the counts at its flip and their rows wait there for the
drop. What `term_df` should hold of a term is counted from the postings of the namespace's
live versions by the writers' rule: a posting counts when its version's newest head is
`live` and it carries that head's group index, so a version's postings under its old group,
until the masking pass deletes them, count once.

A step is a term range. The term space is cut into even ranges, as many as
`knowledge_content_recount_range_postings` goes into the namespace's postings by `term_df`'s
count; term ids are uniform hashes, so a range holds about that many. One statement reads a
range: its counts from the postings, less what `term_df` holds. Its join is built from every
live head of the namespace, since a range's terms are spread over the namespace's documents,
so a range's statement reads its postings and the namespace's live heads, and fewer, larger
ranges read the heads fewer times. A heavy term, one with more postings than a range holds
(the corpus term of a namespace with more chunks than that, a word most chunks hold), is
left out of its range's statement and read in document-key slices, as many as a range goes
into its postings. A slice is a range of posting keys, and of the live heads' full keys that
start with them, so it reads its share of each. The slices' counts are summed and what
`term_df` holds of the term subtracted. The statements' joins and grouping spill to disk
past a fixed size.

A step's corrections are written `knowledge_content_recount_settle_s` after its last read,
longer than a batch takes from its first row insert until its head insert is acknowledged. A
batch between its `term_df` insert and its head insert at a read makes the keys its document
holds read wrong, and its head row lands within the settle time. So the check first asks
whether any head row of the namespace was inserted since the settle time before the step's
first read, by the shard's clock, the one a head row's `ins_time` is set by; the heads'
`ins_time` skip index answers it. If one was, the pass holds back the corrections of the
keys such a document holds, and holds the step: a batch in flight can also cancel a key's
drift so that the key reads as no correction, so only a later read can find the step exact.
It inserts the other corrections after re-reading the namespace's `placement` row and its
org's state: it writes nothing to a namespace no longer `active` at the generation it read
or whose org stopped taking work. The check reads the postings of the documents written, so
it relies on the masking pass leaving an ended version's postings for at least the settle
time after its end, which its window's end gives ([the masking pass](#the-masking-pass)).

A namespace's sweep walks its steps in term order and may span passes. A walk that held
steps is followed by one through the term ranges of the steps it held, adjacent ones joined;
past a few separate ranges they are joined into one from the first held term to the last.
The sweep ends with a walk that holds nothing: the check of its last step clears the mark
with a row of the same key and `ins_time`, which hides the mark it read and leaves a later
mark standing. The pass's cursor keeps each unfinished sweep's mark, its ranges still to
read and the ranges its walk held, or only the mark for a walk through held steps over the
whole term space; a mark written since starts the sweep over. A full cursor drops the walks
through held steps first and the namespace the pass ended on last, and a dropped sweep
starts over as a first walk. A pass killed between its last insert and the clear leaves the
mark, and the next sweep finds nothing to correct. While writes land in every step's window,
the namespace keeps its mark, each walk reads the steps again, and a key a written document
holds stays uncorrected until the writes stop; the other keys' corrections are written at
every walk.

Each pass starts after the namespace the previous pass ended on, so a namespace too large
for one pass does not keep the others waiting. A step starts only while the time left after
the settle wait and the checks still to run covers twice the longest step so far, and twice
the read class's `ch_timeout_read_s`, and its statements end within half of that time; a
heavy term is read within its step, so the pass's length bounds the largest one. A
namespace's plan, the read of its `term_df` sums and corpus postings that cuts its ranges,
is sent under the same rule and gets the same half, and each statement of a step's check
gets half of what the pass has left when it is sent; neither gets less than the read class's
`ch_timeout_read_s`, which they keep outside a supervised pass. So a read that grows with a
namespace is not cut at that bound in every pass, one that overruns its half fails its
namespace and leaves the pass time for the others, and one sent late in a pass ends no
sooner than it would outside one. The checks still to run are those of the steps waiting for
theirs in a namespace that goes on and of the step about to start, each counted as long as
the longest check the pass has run, its clear included; until the pass has run one, they
count as nothing. A check starts only while the pass has as much time left as that longest
check: one it has no time for is not run, its namespace stops, and a later pass reads that
step again. Before a namespace's plan, the pass runs the checks that are due. So no step or
plan is sent with less time than it has outside a supervised pass, a pass that runs out of
time after it has run a check stops reading with time left for its checks and clears, only a
check that runs longer than every check before it ends past the pass, and a namespace the
pass stops at before its first step keeps its turn: the next pass starts at it. A pass with
no time for its first namespace's first step, under twice `ch_timeout_read_s` after the
settle wait, reads nothing and notes a failure. A statement that fails stops that
namespace's sweep for the pass, and the pass goes on with the next namespace. A pass that
runs out of time in a first walk, before one of its steps or one of their checks, is
followed by the next no later than `knowledge_content_recount_behind_interval_seconds` after
it, even when a statement in it failed, as long as it moved a walk past a step. A walk
through held steps does not bring the next pass sooner, and a pass reads such walks only
after every first walk, since under steady writes a sooner read would hold their steps
again. Any other pass that notes a failure, such as one whose every read or insert failed,
is retried after `worker_partial_retry_s`, doubled for each further failing pass in a row,
up to the interval. Each pass reports the corrections it held back (`held`), the steps it
held (`held_steps`) and the oldest standing mark's age (`oldest_mark_s`).

The corrections' deduplication token names the namespace, its mark's `ins_time`, the step's
first read and the corrections, so a retried insert adds them once and no later read's
corrections are taken for a duplicate. Two runners that read the same drift would each add
their correction, so the corrections and the clear are sent only under a fresh workers lease
([background workers](failure-and-recovery.md#background-workers)): each attempt, a retry's
included, starts only once the lease is found fresh after the step's reads, and a stale
runner sends neither and ends its pass, leaving the step, or the mark, to the next runner.
An attempt sent just before the lease went stale can still land, within its statement
deadline. A path marks after the last attempt of the write it covers, so no recount that
read before that attempt landed clears its mark. The pass holds no lease of its own and runs
no mutation.

The pass also keeps two `metering` counts ([metering](#metering)) exact. A marked
namespace's live documents (its versions whose newest head is `live`) are read beside their
running `documents` count with the first step of its walk in the pass, and that step's check
decides the count as it decides the step's corrections: with no head written since the
settle time before the step's first read, the pass inserts the difference as a correcting
row; a held step holds the count too, and the next step read after its check reads it
again. The mark is cleared only once a count is decided.

Each `recount` mark comes with a mark of pass `unembedded` for the namespace's count of
chunks without a vector, which a batch that ends a live version writes too. Once every
walk's checks, and the marks they clear, are in, the pass reads the count of each namespace
so marked that is `active`, of an org that takes work and changing no model, under its
serving model, and while the count is not 0 and no chunk of the namespace is queued under
the model, its live chunks without a vector beside it. A namespace is read only while the
pass has the settle wait left, and one whose read fails leaves the others read. The
difference goes in under the same check after the settle wait, and the mark is cleared
once the count is right or corrected. A namespace with a chunk queued under the model keeps
its mark for a later pass: a drain batch may be landing its vectors. So a chunk outside its
org's cap whose version ended stops counting within a day of its queue draining, and a
count that never reaches 0 is read again only after a write that can leave it off. The
count corrections' tokens name the namespace, the measure, the read and the difference, and
are sent under a fresh workers lease as the term corrections are. A pass reports the rows it
inserted (`counted`) and the counts it held (`held_counts`).

## Vectors of record

A content namespace embeds with `content_embedding_model`, read only under the Postgres
authority: `prefix:<dims>:<served>`, the served embedder's vectors cut to their first `dims`
coordinates and renormalised, at most the model's width, where `<served>` is the label the
served embedder stores its vectors under (`embedding_model` for a provider's model, the fake
embedder's `fake-ngram-<embedding_dim>`). When the setting is empty it is
`prefix:1024:<served>`, the width a 1,024-dimension prefix passed on five BEIR sets
([results](../benchmarks/results.md#document-search-at-a-1024-dimension-prefix)), or the
model's own width when that is narrower. A label the prefix embedder would refuse, one of
another label or wider than `embedding_dim`, is refused by a placement and by a boot whose
cell has content namespaces. A namespace embeds with the models its directory row names,
never the configured one: a search with its serving model, a chunk with each model it is
queued under (`server/embedding/content.py`). A search over memories and documents embeds
its query once and cuts the document query from the same vector at the serving model's
width. The prefix embedder cuts a batch off the event loop, on its one thread, and a query's
one vector on the loop. Memories keep the full width; no float copy of a content vector is
kept. A deployment may embed content with a model of its own ([the content
embedder](#the-content-embedder)).

A chunk version's vector under a model is one `vectors` row
(`server/knowledge/domain/content_vectors.py`, `server/knowledge/store/content_vectors.py`):

- `vector` holds the int8 values and `scale` one float32, the largest magnitude over 127, so
  each coordinate is within half a step. A score is the query's dot product with the values
  times the scale, the reference recall is measured against.
- Its sign code, which `vector_codes.code` holds, has a bit set where the int8 value is
  above 0, bit `j` of word `w` for dimension `64w + j`: sixteen words at 1,024 dimensions.
  It is computed from the int8 values, so a code recomputed from a stored row equals the one
  its writer inserted.
- A query scores codes at signed 4-bit levels: each coordinate over its largest magnitude,
  times 7, rounded. A code's score is `Σ_j 2^j (popcount(code ∧ pos_j) − popcount(code ∧
neg_j))` over the three magnitude bits, six bit counts a word: the levels' dot product
  with the code's bits, which ranks rows as the 4-bit query's dot product with their signs.
- `input_hmac` is the HMAC-SHA-256 of the chunk's embedding input under a subkey HKDF
  derives from the version's document key with a label of its own
  (`content_seal.input_digest`), so a digest matches only for the document's writer, which
  holds the key, and the key's bytes serve one algorithm each. The row also carries its
  chunk's `hidden` flag and `hidden_passage`; no column of it is sealed.

`bench/beir_knowledge.py --sign-codes 1024` measures both on a BEIR corpus's real vectors
([results](../benchmarks/results.md#vectors-of-record-and-sign-codes)).

A writer's batch keeps the vectors of the chunks an edit left alone
(`server/knowledge/app/content_vectors.py`). It reads the document's live version's rows
under the model, by the key prefix `(content_version, org_id, ns_id, doc_key)` and the
model, so the read selects granules only in the parts that hold that version and no other
document's rows. It matches them in process against the digests of the new chunks' inputs
under the live version's key. A match is written for the new version with its digest under
the new version's key and the new chunk's hidden flag and passage; the rest are queued.

## Code rows

A chunk version's `vector_codes` row holds its sign code, its version's access-group index,
which the batch's writer bucket gives the group, its key and its IVF list, with the
namespace's ids and no identity strings (`server/knowledge/store/vector_codes.py`). A slice
is a namespace's rows on one shard, with a space of its own under each model. A list id
carries its centres' generation in its top 8 bits (`vector_lists.list_id`), so the rows of
two generations never share a list. A generation's fine centres are `vector_centres` rows at
level 0 under the list ids their code rows carry, and the generation is complete once a row
with `complete = 1` is stored; only the newest complete generation is read. A slice with no
complete generation has one list, list 0, of generation 0. Trained generations run from 1
to 255 and wrap to 1, and a slice keeps at most two, so of two the newer is the one fewer
than 128 steps ahead.

A batch inserts a code row for each `vectors` row it inserts, and for each stored vector of
a version it narrows, widens or restores: a `live` head whose version's newest head before
it was not `live` or named another group (`vector_lists.recoded`). Those vectors are read by
key, content version first, as `vectors`' key leads, so the read selects only the parts
holding them. A head that keeps the state and the group (`hidden_visible`, a label, other
metadata) codes nothing. Each row takes the index the batch's bucket gives its version's
group: the batch interns the stored group of a version it codes whose entry carries none,
and a version whose group the shard does not hold admits nobody and gets no code row
(`content_vectors.to_code`).

After its log is written and just before its rows are sent, the batch reads the slice's
generations, one small read of `vector_centres` by its key's prefix, so a batch that codes
into one generation alone was sent before the next one's centres were visible. The bucket
loads a generation's centres again only when that generation or its newest `ins_time`
changed, so a recomputed centre replaces the one it holds (`content_vectors.SliceLists`).
Each row joins its nearest centre's list by dot product of its int8 values, never a zero
centre's, a list a recompute left empty, unless every centre of the generation is zero:
each row then joins the generation's lowest list (`vector_lists.assign`). The int8 dot
products are whole numbers, exact in float64, each scaled by one multiplication, so a
chunk's list never depends on the rows coded beside it: a batch and a training's re-list
that code one chunk against one generation give it one key. While a training builds the
next generation, whose centres are stored and whose complete row is not, each row is coded
into both generations with one group index and one `ins_time` ([training](#training)); its
bitmap rows count the chunk once.

`vector_codes` is a ReplacingMergeTree on `ins_time` whose key holds no group index, so a
chunk's newer row replaces its older one in the same list, and the head check decides access
whatever group a row carries. A centre recompute moves centres, so a chunk coded again after
one may join another list of the same generation, and its older row stays beside the new one
until the slice's next training (see the recompute below). A batch whose heads did not land
may leave the rows it coded again under a group its head did not take: a widening's rows
would pass the vector leg for readers the head check refuses, and a narrowing's would keep
the version out of the vector leg of its group's other readers. So the close of such a
batch, by its holder or by the next take ([content writers](content-writers.md#epochs)),
reads the heads of the versions it wrote a `live` head for that have a head of their own,
and codes again, under the index of its newest head's group, each it coded again whose
newest head is still `live` (`vector_lists.miscoded`), before the batch's `withdrawn` heads.
Those rows are not logged. A version whose newest head is not `live` keeps the rows, which
the head check refuses. A batch whose log row left with the table's TTL is not closed, and
its rows stay until the version is coded again. The batch log leaves the code rows out: a
restore's replay codes each logged batch again with `content_vectors.to_code` and
`content_vectors.code_rows`, against the restored slice's newest complete generation.

## Training

The writer of a namespace's lowest bucket on a shard trains that shard's slice, under the
bucket's lease (`server/knowledge/app/vector_training.py`). A batch starts a check of the
slice once `content_training_check_seconds` have passed since the last one, and a batch
inside that window leaves its check for the window's end, so rows that land then are looked
at though no batch follows. A check whose bucket lost its lease or is stopping reads
nothing. A check counts the slice's code rows by model and generation, one scan of
`vector_codes`' key columns, and trains each space that is due, the serving model's and the
one a switch builds (`vector_lists.due`):

- a space with no complete generation once its code rows pass `content_exhaustive_rows`;
- a trained one once it holds `content_retrain_growth` times the rows its complete row
  records;
- a trained one once the recall check raised its probes after its newest complete
  generation's complete row, so a raise trains the space once. The raise is a `pass_marks`
  row of the space's own model (`vector_codes.probes_pass`), so a raise measured under one
  model never applies to another after a change of model.

Of a space that is not due, the check deletes what a training that stopped or failed left,
every generation but the newest complete one, under the training mark as step 1 below does:
only the slice's trainer checks it, one check at a time.

A training builds generation g+1 after g, the newest complete one:

1. It writes the slice's `training` mark in `pass_marks` with its lease's nonce, reads the
   `masking` pass's watermark and writes the mark again with it, then reads the namespace's
   directory row from Postgres. A namespace that is not `active` clears the mark and trains
   nothing. Every other generation of the space, what a stopped training left, is deleted.
2. It samples the slice's vectors by their key's hash, 76 rows a list and at most
   `content_training_sample_rows`, and runs spherical k-means into a list per
   `content_list_rows` code rows. A list with fewer than `content_list_min_rows` sample rows
   is merged into its nearest, a round at a time, so each centre is the unit mean of at
   least that many vectors; a coarse level of about the square root of the lists' number
   sits above them. The sample and k-means hold the sample and about half as much again, so
   a server's processes run them one at a time, under a lock on a file they share, which a
   cancelled training's k-means holds until its thread ends; the rest of a training runs
   beside other slices'. The centres go in one insert, as int8 with a scale, and the
   training waits the send bound: every batch that read the generations before they were
   visible has landed, and every later batch codes into both generations.
3. The re-list reads g's code rows `content_relist_page_rows` at a time in key order, the
   newest row of each key with its int8 vector, read by the content versions the page
   names. Each chunk with no g+1 row at the same or a later `ins_time` is coded into g+1 by
   the writers' own assignment, with its g row's group index and `ins_time`, so a narrowing
   or a widening written since step 2, which wrote both generations later against the same
   centres, wins over it.
4. A second re-list codes the rows that batches which read the generations before step 2
   landed during the first. The centre recompute sets g+1's centres, the complete row
   records its lists and the rows trained on, and the space's probes mark, read after that
   row, is cleared if the space's growth made the training due, so a raise written while it
   ran, measured on g's lists, goes too. A training only a raise made due keeps the raise it
   answered: a slice that misses at the probe table's probes would miss again at them with
   new centres. It also keeps a raise written while it ran, as it keeps the one it answered.
   Then g's centres are deleted, the send bound waited, and g's code rows deleted: a batch
   that read the generations before the complete row or the centres' delete may still code
   into g, and lands within the bound, so none codes into g after its rows' delete. The mark
   is cleared once those deletes applied: a lightweight delete waits for its mutation.

A search reads g until g+1's complete row lands and g+1 after it, one consistent set of
centres and lists. A mark is live while its nonce still holds the bucket's lease
(`vector_training.live_training`). One whose lease expired, was released, taken over or
handed over is a stopped training: its incomplete generation is never read, and the next
check deletes it. A training that fails without losing its lease clears its mark, and a
later check tries again.

The centre recompute (`vector_training.recompute`) sets each fine centre to the unit mean of
the int8 vectors its list keeps, read a page at a time, or to zero for a list left empty,
which no writer assigns to, and each coarse centre to its fine centres' mean weighted by
their rows. Its rows go in one insert, then the rows they replace, those of an earlier
`ins_time`, are deleted: a read between the two takes the newest row of each list, and each
writer's next batch loads the generation's centres again, since its newest `ins_time` moved.
`vector_training.recompute_slice` recomputes every complete generation of a slice and leaves
a slice with a live mark as it is. Neither merges lists: after a recompute, or as writers
add rows, a list may hold fewer than `content_list_min_rows`, which bounds a list only when
it is trained, and rows coded after a recompute's read are in the next one's means. Nor do
they move code rows: a narrowing, a widening or a restore after a recompute codes the
version against the moved centres, so a chunk may join another list of the same generation,
under a key its older row does not share. The older row, with the older group index, stays
until the slice's next training, whose re-list codes both into one key of the new
generation, where the newer `ins_time` wins. Meanwhile it passes the vector leg for readers
a narrowing removed, whom the head check refuses, so it takes a candidate slot, and it
counts in the next recompute's means and in the slice's rows.

The coverage check (`vector_training.cover`) codes each vector of the namespace's live
versions with no code row in its space's newest complete generation, by the same assignment
and with its version's group index in its writer bucket. The vectors' keys come off one
anti-join of `vectors` on the code rows, with no time limit, which reads the key columns of
the namespace's partition once. They go to a temporary file as fast as the response sends
them, so the scan never waits on the coding, whose pages of `content_relist_page_rows` keys
then read their vectors by key, the keys sent as an external table, so a page reads only its
own keys' vectors however many chunks their versions hold. A restore's re-list and a move's
check before its flip are this call.

The sample, the re-list, the recompute and the coverage check are background scans and keep
the default read settings; the read of the marks sends `ch.SHARD_KEYED_READ`. The deletes
run under the housekeeping paths `knowledge.vector_training` and `knowledge.centre_recompute`
of the governance journal ([governance journal](../reference/governance-journal.md)): no
search reads the rows they remove.

## The vector leg

A search's vector leg runs on each shard in scope over every slice of the scope the shard
holds, on the warehouse's search service, as an arm of the shard's one candidate statement
([a content search](#a-content-search), `vector_codes.leg_parts`,
`server/knowledge/app/vector_leg.py`). It reads `vector_codes`, `vector_centres` and
`access_principal_groups`, and no table by key, so its code scan sets the server's default
read settings again in its own `SETTINGS` (`ch.SHARD_SCAN_READ`). A whole-org search whose
org holds a set reads the org's lists instead on each shard that holds them ([org
lists](#org-lists)).

The statement finds each slice's newest complete generation from the complete rows of
`vector_centres`. A slice with no complete generation scores every code row of list 0, and
one at or below `content_exhaustive_rows` code rows every code row of its newest complete
generation: the rows a training codes into its next generation are not read before its
complete row lands. A larger slice ranks its newest complete generation's coarse centres by
the query's dot product, takes the `coarse` best, and reads the code rows of the best
`probes` lists among the fine centres under them. A centre is its newest row, so a recompute
stopped between its insert and its delete reads the new centre. A code row's score is its
code's score against the query's 4-bit words (`content_vectors.code_scores`).

Each namespace is read under its serving model, so while a namespace of the shard changes
model ([a change of model](#a-change-of-model)) one statement can score two models of
different widths. A statement over more than one model scores each through a `multiIf` on
the row's model and runs with `short_circuit_function_evaluation = 'force_enable'`: without
it ClickHouse computes every model's dot product or code score on every row, and a row of
another width fails the statement. A statement over one model keeps the default. The
setting is sent beside the statement's text, not in a `SETTINGS` clause, which inside a
subquery or a `WITH` item does not reach its expressions: a statement that composes the leg
sends it for the whole.

A slice's probes come from `content_probe_table` (`vector_lists.plan`): the probes a lone
slice read whole takes at its list count, interpolated in log space, held at the table's
first count's probes below it, where none were measured, and grown at the table's slope past
its last, times a factor for the caller's readable share of the slice times the request
filter's estimated share, and a factor for the slices in scope, at most every list.
The recall check's probes mark of the slice's serving model raises them. One keyed statement
a shard reads what the plan needs (`vector_codes.slice_stats`): the lists of each slice's
newest complete generation, that mark, and the bitmaps' counts of its code rows and of the
caller's readable ones, both upper bounds ([bitmaps](#bitmaps)). Each shard's plan reads
`content_probe_table` once and carries its `coarse` to that shard's statement.

The caller's access is tested while the codes are scanned. Each namespace's readable bitmap
is computed once in the statement: the OR of the caller's principals' rows under source 0,
and under a source the request shows for a fetch-only group, with principal 0's rows in an
ordinary namespace, less (`bitmapAndnot`) the `ALL` rows of each source the request
withholds there (`AccessScope.withheld_sources`). A code row passes when its namespace's
bitmap holds its group index (`bitmapContains`). In a mirror namespace principal 0's rows
pass no one. The page's head check still decides each row: a code row carries no state.

Each shard returns its best `vector_lists.shard_keep` candidates by code score, equal scores
by key: twice `content_rescore_limit` over the shards, at least `content_rescore_round` and
at most the limit. A shard that returns that many reports the last one's code score as its
bound, which its rows not returned score at most. A statement continues below a candidate
with `after`.

The union of the shards' candidates is rescored by int8 in rounds of
`content_rescore_round`, best code score first. Each round sends one statement to each shard
holding any of its candidates, all at once, on the search service: it reads `vectors` by
key, content version first, and returns the dot product of the query with each int8 vector
times its scale, and the chunk's `hidden` flag and passage (`vector_codes.rescore`). A
candidate whose vector is gone has no answer. After each round, a least-squares line of the
rescored int8 scores on their code scores gives the best unrescored candidate's estimate:
the line at its code score plus `content_rescore_margin` times the line's residual standard
deviation. Rescoring stops once the rounds have sent the search's fusion depth and that
estimate is below the 10th rescored score (`vector_lists.rescoring_done`), or once they have
sent `content_rescore_limit` candidates. A candidate counts once sent, answered or not, so a
shard that never answers does not keep the rounds going. The best unrescored code score is
the union's next one, or the bound of a shard whose returned candidates are all rescored,
where that is higher. The margin is in deviations, so a code score is never compared with an
int8 score. A shard's bound counts every row its statement returned, those of a namespace
the search does not serve too, though only the served ones are candidates. Before a round, a
shard whose returned candidates are all rescored and whose bound reaches the code score of
the last candidate the round would take is asked once for its rows below the last one it
returned, a candidate statement of the vector leg alone (`vector_leg.rescore_rounds`). Past
the stage's cut-off no round starts and no shard is asked for more.

The leg and the rescoring carry the query's vector and words in their text, so both run with
`LOG_TEXT_CUT`: the query log keeps neither.

A probed list reads whole 256-row granules in each part of its partition, so small parts
beside a partition's big one add granules to every list read. The forced merge
(`vector_codes_merge.forced_merge`, run by the compaction pass) merges each `vector_codes`
partition whose rows outside its largest part pass `content_codes_merge_share` into one part
with `OPTIMIZE TABLE … PARTITION ID … FINAL`, on the writer service, one partition at a
time. It starts none while a training mark of the shard is live, and none while a due
partition merges on any replica. On ClickHouse Cloud `OPTIMIZE` returns before its merge
lands, and the merge may not be listed yet, so after each `OPTIMIZE` the partitions are read
again. When a partition it merged is due again, fewer rows outside its largest part than
before the merge mean the merge landed and writers refilled it, and the run goes on to the
next due partition; as many or more mean the merge may be in flight, and the run ends. The
merges of every replica are read through `clusterAllReplicas('default', …)`, those of the
answering server alone only where it has no `default` cluster; any other failure, such as a
replica that does not answer, ends the run with no merge.

## Org lists

A whole-org search over many small namespaces reads every slice's own lists, so its scan
grows with the slices in scope. An org's lists put every namespace's rows under one set of
lists per model, which a whole-org search probes once (`server/knowledge/app/org_lists.py`,
`server/knowledge/store/org_lists.py`, `server/knowledge/domain/org_lists.py`). Under the
Postgres authority alone: ClickHouse-only and Loom Lite have no content shard, write no org
row and send no org statement.

**Where the rows live.** Each chunk version's code row under its org list is a
`vector_codes_org` row on its namespace's shard: the columns of `vector_codes`, the org list
in place of the slice's, and `summed` set on a row its generation's re-list placed. The
org's set is on the cell's ClickHouse, in `loom.content_org_lists`, an AggregatingMergeTree
keyed by org, model, generation and level: a three-level tree (top and middle nodes, then
the lists), each list's trained centre, each list's exact Int64 sums of its members' int8
vectors with their count, and the records below. An insert adds its `delta` to `sums`
(`sumForEach`), so the masking pass adds and subtracts with integer arithmetic and a sum
holds its members exactly. A list id carries its generation in its top 8 bits, as a slice's
does, and the lists under a middle node are consecutive, so a middle node holds one range.
Generation and list counts follow a slice's: `content_list_rows` rows a list, trained on at
most `content_training_sample_rows`. The table has an `org` column, so an org's deletion
takes its rows, and no partition: one org's set is small beside its shards' rows.

**Training.** A writer's training check (`content_training_check_seconds`) also starts a
check of its org, under the org's lease `content-org-lists:<org_id>`. The check counts the
org's code rows on each shard from the bitmaps (`COUNT` rows, zero for a shard the org
left). It deletes the set of a model no namespace serves any more, generation by
generation, in step 1's order. Then it does one step of what is due for each model its
namespaces serve:

1. a generation neither complete nor being built, which a stopped training or an older
   complete one left, is deleted: first its own row and its `COMPLETE` record, which writers
   and searches read, then, once `content_org_lists_state_ttl_s` and the send bound have
   passed, its rows on every shard of the org, then the rest. A deletion cut short leaves
   rows with no generation row, which the next check deletes the same way;
2. a generation being built re-lists each namespace serving the model on each of its shards.
   The first check that leaves none to re-list records the namespaces serving it then
   (`SWEPT`), and a later check turns the generation `COMPLETE` once the masking pass has
   covered (`COVERED`) each of those still serving it, or each serving one when none of
   those still does. The masking pass may cover a shard while the training still re-lists
   the next; a namespace placed after the sweep waits for none, and a search reads the org's
   lists for it once it is covered;
3. a complete generation re-lists a namespace that came to serve the model or reached a
   shard since;
4. a new generation is trained once the org's code rows, as each slice's newest complete
   generation holds them, pass `content_exhaustive_rows` with no set, or reach
   `content_retrain_growth` times the rows the complete one was trained on: spherical
   k-means on a sample across the org's namespaces, each slice's share by its rows, into
   lists merged below `content_list_min_rows`, then k-means of the lists into about L^(2/3)
   middle nodes and of those into about L^(1/3) top nodes. Shard rows of no generation the
   cell holds go first, and the tree's rows go in one insert.

Writers code each new row into the newest complete generation and the one being built
(`org_lists.code_rows`), read from a cache of `content_org_lists_state_ttl_s`; a training
waits that long and the send bound before it re-lists, so every batch that read the state
before the new generation has landed by then. A row joins a list through the tree: the
`content_org_tree_beam` best top nodes by dot product, the best middle nodes under them,
then the nearest list under those, never one whose centre is zero.

**The re-list** of a namespace on a shard reads its slice from the slice's newest complete
generation, which holds a code row of every chunk, a page of `content_relist_page_rows` at a
time, and inserts each chunk's summed row with its code row's group index and `ins_time`.
After each page it reads the page's versions' heads by key and deletes the rows of each
version superseded, erased or withdrawn since: the masking pass deletes those of a version
that ends later. When the slice's training replaces that generation meanwhile, whose rows it
then deletes, the re-list starts again from the new one. The summed rows an earlier attempt
left, which no sum holds yet, go first, found for every namespace the check re-lists on the
shard in one read. It records the namespace `RELISTED` on the shard with the rows it placed.

**The sums.** A list's sums hold only its re-lists' members. A write joins the nearest list
and adds nothing, and the retraining at `content_retrain_growth` bounds how far the rows
drift from their centres. Every change to a sum runs in the masking pass on the shard's
writer service, one run at a time, so no delete lands between a member's read and its sum:

- after its deletes, a run adds the members of the namespaces re-listed on the shard and not
  covered yet, a generation's together: it records them in its sum (`SUMMING`, with the
  sum's `run`), finds their ranges of lists in one read, about `content_relist_page_rows`
  members a range, and reads each range once for all of them, in list order. Each range's
  deltas go in one insert with the record of how far the sum got (`SUMMED`), under a
  deduplication token, and a member below where an earlier sum of its namespace got is left
  out. It then records each namespace `COVERED` on the shard. A summed row whose vector is
  gone was erased before the sums and never counts;
- before its deletes, a run reads the summed rows its delete on `vector_codes_org` names,
  with their vectors by key, a page of versions at a time, and subtracts each one whose
  generation re-listed its namespace on the shard and whose list its namespace's sums have
  reached there. That delete takes superseded, erased and withdrawn versions, never a
  deleted one: a restore that lands between the subtraction and the delete would leave the
  sums short. A deleted version's rows and members stay until it is erased, its namespace
  dropped or its generation replaced, and the head check refuses them meanwhile;
- after its deletes, a run also takes namespaces' members out of the sums of a model their
  directory rows retire or no longer name, an org's namespaces under a model together. It
  finds their versions from their vectors under the model, since a member counts only while
  its vector is there, a page of `content_relist_page_rows` vectors at a time with each
  version in one page: `vectors` leads with the content version, so the pages read the
  namespaces' partitions once, each from where the last ended. It then deletes their rows of
  that model on the shard, and their records with one statement. A change of model deletes
  the old space once no set holds the namespace's members there (`org_lists.holds`), then
  the namespace's org rows of that model.

A page's deltas and its versions' `SUBTRACTED` records go in one insert under a token drawn
from the run and its step, so a retried insert adds nothing twice, and a version with a
record is skipped, so a run whose delete did not follow, or a replay after a restore of the
shard, subtracts it once. A run with nothing to stage still sums and retires.

A complete generation's list centres are the unit means of their sums, zero for a list with
no member left, which no row joins and no search probes; until it is complete, writers join
the trained centres. The compaction pass moves the rows of an emptied list of a complete
generation, one whose sums count no member, writes since its re-list, to their nearest
remaining lists, never another emptied one, and deletes the moved rows from the empty one by
key. It reads which lists count a member with one statement over the generation's counts,
not their sums.

`vector_codes_org` is keyed by org, model and list, and the statements that name versions
(the masking pass's delete and reads, a re-list's and a move's deletes) know their content
versions and not their lists, so the table carries a set index on `content_version` and each
such statement names the versions in a term of its own, which the index reads. A statement
over namespaces reads the org's rows on the shard, since the namespace follows the list in
the key, so it names every namespace it serves at once. A list of keys, versions, lists or
namespaces is bound in as many parameters as one form field carries each.

**The search.** A whole-org search whose slices serve one model reads the org's lists when
the rows the caller reads, as the bitmaps count them, are at least
`knowledge_content_org_lists_min_share` of the org's (`COUNT`): below that the org's lists
scan more rows the caller does not read than the slices' own lists do. It takes the newest
complete generation, its probes from `content_probe_table` at its list count and the
caller's readable share as for one slice read whole, and the lists under enough middle nodes
to hold twice them. On each shard where that generation covers every namespace the search
reads, the candidate statement's vector leg scans those lists of `vector_codes_org` across
the org's namespaces there, with the same code score, access test and order as a slice's
scan; every other shard, and every shard when the org has no complete set or its read
fails, reads its slices' own lists. The recall check samples only the shards that read their
slices' own lists.

**Erasure, restores and moves.** The masking pass deletes a version's `vector_codes_org`
rows with its `vectors` rows and a dropped namespace's with its other rows, after taking
them out of the sums, then deletes the dropped namespace's records on the shard. A restore
of the cell's ClickHouse drops every set (`loom reconcile`, `org_lists_reset`), since its
sums may predate subtractions whose records are gone; whole-org searches read the slices'
own lists until each org trains again. A [restore](#restore) of a content shard, whole or
one org, drops the sets of this cell's orgs with rows in its backup before any of them
serves again (`org_lists.after_shard_restore`): their sums may count members the restored
rows lack, and the restored org list rows lack the chunks the replay brings back. As when a
check drops a generation, the sets' own and complete rows go first and the rest once every
writer and search has read the state again, so a writer that read it before still finds
its lists. The restored shard's `vector_codes_org` rows of those orgs then go, whether or
not they held a set, and so do the restored namespaces' rows on their other shards: no set
holds them, and a training that reuses a dropped set's generation number deletes other
generations' rows only on the shards where a namespace of the org serves, which the restored
ones do not until the run ends. A move of an org between cells carries its sets as a
`fenced` table ([moving an org](cells.md#content-shards)). The deletes of sets and org rows
run under the housekeeping path `knowledge.org_lists` of the governance journal.

## A content search

A search of content namespaces (`server/knowledge/app/content_search.py`) runs under the
Postgres authority alone; ClickHouse-only and Loom Lite keep the cell's search, and no
namespace is served from content shards until the content tier's cutover routes
`knowledge.search` to it. It resolves its namespaces through the directory and the caller's
access scope (`access_scope.shard_scope`), and takes its scope class from the namespaces it
resolved: one, more, or the whole org. The class sets the search's deadline, its budget in
`OP_SHAPE_BUDGETS_P99_MS`, and C. The search embeds its query once for each serving model,
and beside the embeds plans each shard's statement from this process's caches: each slice's
plan (`vector_codes.slice_stats`, refreshed by the bitmaps' counts each candidate statement
returns, and read again `knowledge_bm25_corpus_ttl_s` after its last read, so a raised probe
count or a new generation reaches a caller however often it searches), a statement a shard
for what the cache misses, and the lexical leg's plan, each namespace's read of each term at
the namespace's own boundary ([the lexical leg](#the-lexical-leg)), for the caller's
readable share of each namespace's code rows as the bitmaps count them, off the event loop.

Each shard planned gets one candidate statement, whatever its slice count, all sent at once
to the warehouse's search service (`content_search.candidate_sql`). It computes the caller's
readable bitmap of each namespace once, runs the vector leg and the lexical leg under those
bitmaps, and returns each namespace's `placement` row and the bitmaps' counts of its code
rows. It reads no table by key but its postings ranges: it runs with the keyed-read settings
(`ch.SHARD_KEYED_READ`), `content_candidate_threads` threads, `LOG_TEXT_CUT` and a query id,
and its code scan's subquery sets the server's defaults again. The server's time to plan it
grows with the scope's namespaces on the shard, each a bitmap and its reads, and the lexical
leg bounds its cut ranges ([the lexical leg](#the-lexical-leg)). At the default 64 ranges, a
statement of both legs and five query terms, each cut in every namespace, takes ClickHouse
26.12 with four CPUs about 0.51 s over 100 namespaces, 0.72 s over 150, 0.93 s over 200 and
1.22 s over 260; when one of the terms is read to a limit in each namespace, that branch
adds about 0.15 to 0.3 s. Those times are on empty tables, so planning alone: at the default
target of 32,768 postings a cut read, the statement over 200 namespaces also reads about 33
million posting rows. The candidate stage has the deadline less the rescoring and page
stages' p99, and never less than half the time left after the plan stage, which waits on the
embeds. So of the whole-org budget's 900 ms a shard has time for about 100 of the org's
namespaces on it, fewer when terms are read to a limit, and past that the search loses the
shard's part at the cut-off. The search keeps each statement within the server's parse and
request limits ([the statement's size](#the-statements-size)). A namespace its
`placement` row does not serve is dropped from the answer as `content_placement.verdict`
decides: a `restoring` one is left out and named, and a moved one reads the directory again
once, then refuses.

The shards' vector candidates are rescored in rounds ([the vector leg](#the-vector-leg)),
and beside the rounds the best C lexical candidates of all the shards, by their scores over
the ranges read, are completed from `chunk_terms`: one keyed statement a shard holding one
scores each over every query term. A content version names one version of one document, so
the statement reads by the key's lead, each candidate's content version, the rows of each
candidate's document, and keeps its chunk's by namespace, chunk and posting key. The two
legs are fused by reciprocal rank over each one's best `knowledge_content_fusion_depth`, or
over as many as main's search fuses for the page when that is more (three times the page, at
least 20: `search_legs.fused_rows`), with the cell's weights and `search_fusion_rrf_k`,
equal scores by key. Each leg fuses at most what it holds: the vector leg's rounds send at
least that depth to rescoring, up to `content_rescore_limit`, and another rescoring round
never lengthens the fused list; the lexical leg holds its C completed candidates, so a page
of more than a third of C fuses at most C of that leg.

The page is the fused order's first passing candidates. One round sends a statement to each
shard holding one of the fused top `limit` or of the `content_page_margin` after them: it
reads each one's newest head row by key and passes it when its state is `live`, its group
passes the caller's access, no withholding term of the request matches it, its chunk is not
hidden or its passage is one the head shows (any, for a person's `include_hidden` over
HTTP), the cell's label scope reads it, and, for a shared-only read, it is shared; in the
same statement it reads the segments of the passing page candidates. It reads each table
once: the heads in a scalar subquery, which runs once where a `WITH` subquery runs at each
reference, and the segments of the page candidates by their document versions, which the
check's result then joins. A mirrored copy also passes the cell's check of its stored list
(`access_scope.mirror_admitted`). The margin replaces what the check refused, in order, and
one more statement a shard reads their segments; only when the margin runs out does a refill
round check the next `content_refill_heads`, at most `content_refill_rounds` of them. The
page's segments open under their document keys ([sealing](#sealing)).

The search answers by its deadline. Its stages run in turn: the query's embeds beside the
scope's term statistics and each shard's plan; the candidate statements; rescoring, its
follow-ups and completion; and the page, its refill rounds, its segments and the source
keys. Each stage waits until its own cut-off, set as it starts: the deadline less the p99 of
each later stage's whole time over this process's searches of the scope's class, the last
`content_hedge_window` of them once it has timed `content_hedge_min_samples`
(`content_search.cut_off`). A stage is several statements in turn, and a round of them waits
for its slowest shard, so a stage's time, not one statement's, is what the stages before it
set aside. The page waits until the deadline. A stage keeps at least
`content_stage_floor_share` of the time left whatever the later stages set aside: their
times come only from stages that ran, so without it a slow spell would leave a stage no
time, no later stage would run, and their times would never fall. While a later stage is
timed fewer than `content_hedge_min_samples` times, as on a process that just started, it
may need any of the time left, and the stage keeps that share alone. A stage that sent no
statement before its cut-off is not timed, as it ran nothing. A statement a stage's cut-off
passes is cancelled, and one that fails loses only its shard's part of that stage: a shard's
plan, its candidate statement, completion, rescoring, a follow-up, the page's check of its
candidates, their segments and a mirrored copy's stored lists. A shard whose plan failed or
was not read by its cut-off is sent no candidate statement, and a model whose embed did not
answer by then loses its slices' vector leg, while their lexical leg still runs. Term
statistics that failed or were not read by then leave the lexical leg no plan, and each
shard is sent its vector leg alone. The searches of a process that miss the same term
statistics, or the same slices' plans for the same caller, share one read while it runs. The
cut-off stops only a search's wait for that read: the read runs on and fills its cache, so
the next search of the scope finds the term statistics, and the caller's next search the
plans. A read older than `content_shared_read_budgets` of the search's budgets outlived the
searches that started it and may have stalled, so a search then sends its own, which the
later ones share, while the old one runs on. A search whose plan is late ends at about half
its budget, so at one budget a caller searching back to back over a stalled read would send
a read every second search; the default of four sends at most one new read in place of a
stalled one every four budgets, an estimate. A shared read counts on no search's scan slots
([search cost per tenant](failure-and-recovery.md#search-cost-per-tenant)), so one search's
refusal fails no other. A query with no term long enough to index reads no term statistics,
as its lexical leg has nothing to read. An answer the deadline cut, a shard or the term
statistics that failed or a lost vector leg, an early page a caller asked for, a page still
short after its last refill round, and a lexical read cut at a namespace's boundary each say
so in the knowledge entry of its coverage, the first of them that holds, which names
readable namespaces only and never a shard; after a cut the entry's `lexical` is `capped`
whichever holds first. A namespace a follow-up's `placement` row no longer serves is left
out and named, as the search reads the directory no more.

The memory stack's knowledge read of a content namespace is a search's page ranked by the
vector leg alone (`vector_only`): no lexical or glossary leg runs, so a passage with no
vector is never served, as the cell's semantic read serves none. Each passage is a chunk hit
of its document's version at its head's revision, with the class its text is read by and its
section's noise label, and the page comes with the search's coverage, whose `unembedded`
entry names the namespaces that hold such passages (`stack_knowledge.content_ranked`).

### Hedging

A process keeps the recent answer times of each shard and statement kind (candidate,
follow-up, rescoring, completion, page, segments), the last `content_hedge_window`, and
nothing replica-wide, so each build of a rolling upgrade hedges on what it saw. Once it has
timed `content_hedge_min_samples` of a kind from a shard, a statement of that kind the shard
has not answered by their p95 is sent again on a new connection to the same search service,
which its balancer may send to another replica. The first answer wins; the other statement
is cancelled, and killed by its query id, the request's
(`ch_request_cost.request_query_id`), on every replica of the cluster `ch_cluster` names
after the answer (`content_search.hedged`). A server with no cluster of that name, or with
no Keeper for a statement across it, is one server and kills it itself, as it does with a
`ch_cluster` of '', and a statement it finds already ended needs no kill. A hedge never goes
to the writer service.

### The glossary leg

A content search matches its query against governed definitions as knowledge.search's
glossary pass does ([matching the namespace's
glossary](../features/knowledge.md#matching-the-namespaces-glossary)) when its request sends
`glossary: true`, or sends none while `content_search_glossary` is on
(`server/knowledge/app/content_glossary.py`). It compares the definitions of
`glossary_namespaces`, or of the addressed namespace, and checks each as a read before
anything is read: one the caller may not read refuses the search with 403. The match
(`named_definitions`, under the term leg's limits) starts with the search, beside its scope
resolution and its embeds, and the candidate statements wait for it at most
`memory_term_leg_wait_ms` after the embeds are done, and never past their cut-off. A match
not done by then is cancelled: the statements go without the names, the answer's `glossary`
block says `timed_out`, and the coverage's knowledge entry says the deadline cut the answer.
The term statistics of the query's own words are read at once, as without the leg, so a slow
embed or match never costs the lexical leg; the words the names add are read once the match
has settled. Names whose words are not read by the cut-off are dropped the same way, and the
block says `failed` when that read failed. The names are dropped the same way when the
query's own statistics are not read, as no shard is then sent a lexical leg for them to
join. The pass's own rules decide the block's status, its receipts and the other names
(`glossary_search.decide`), so the two searches agree on what a query names. An answer whose
scope resolved no namespace searched nothing and carries no block.

Under `expanded`, the lexical leg of each shard's one candidate statement also looks for the
first `content_glossary_names_max` of the other names, leaving out a name too short to index
(`content_glossary.synonyms`). The query is scored as though it named the definition's term:
the term's words take the place of the name the query holds, and in a passage each
occurrence of another name counts as one occurrence of each of the term's words, so a
passage that says another name twice scores as one that says the term twice. A name of
several words occurs as often as its rarest word, as a posting holds no positions. A name
that shares a word with the term, such as "Phoenix" beside "Project Phoenix", adds nothing:
the shared word already counts it, and without positions its occurrences inside the term
cannot be told apart. Of two names where one holds every word of the other, such as
"recurring revenue" inside "annual recurring revenue", only the shorter counts, as a passage
that says the longer says the shorter too. Each of the term's words takes its document
frequency plus each name's, and the names' words are read in the term statistics and the
postings as the query's are (`content_glossary.summed`). Completion counts the names the
same way from `chunk_terms`. A pair the statement reads counts as the query's words, whose
pair it is, and adds its own weight and no name's occurrence.

A passage that holds none of the query's own words was found by the names alone; with no
vector rank in fusion it is glossary-only. It must hold every word of a name the query does
not hold, and each statement returns at most `glossary_search.glossary_room` of them, a
quarter of the page and at least one, beside its best lexical candidates; each statement
keeps them in a bounded sorted array, so its rows are never sorted whole. Of all the shards'
rows the names alone found, completion and fusion take the best quarter of the page and
`content_page_margin` more, so they take no ordinary passage's place. The page serves at
most a quarter, walking past the others. A glossary-only passage is served with
`glossary_name`, the first name its opened text holds whole, as the pass serves its own. One
whose text holds none is dropped, and the page walks on once from where it stopped, within
the refill rounds left, opening only the passages it adds. One of those that holds no name
either is dropped too, and while the fused list holds more the coverage says the page is
short.

## Get, list and grep

A content namespace's reads by address (`server/knowledge/app/shard_reads.py`) run under the
Postgres authority alone, beside [a content search](#a-content-search): ClickHouse-only and
Loom Lite keep the cell's reads, and no namespace is served from them until the content
tier's cutover routes `knowledge.get`, `knowledge.list` and `knowledge.grep` to them. Each
resolves its namespaces and the caller's access scope (`access_scope.shard_scope`) once,
which refuses a strict caller whose withhold state was not read, and sends its statements to
the shards' search services (`server/knowledge/store/shard_reads.py`), hedged as a search's
are. Each statement reads the `placement` row of every namespace it reads beside its own
rows, so a restoring namespace is left out and named in coverage and a moved one reads the
directory again once; it reads by key or key range with `ch.SHARD_KEYED_READ`, and its head
check is the page's: access, label scope, withholding and, for a shared-only read, shared
heads. A document's head is its newest row that is not `withdrawn`, the state that closes a
batch that did not land, as the writer reads it (`content_batch.current`); an erased or
taken-back document has no head and is served by no read. No predicate reads a sealed
column: the process opens the segments under the version's document key
([sealing](#sealing)) and leaves out what the read does not serve.

A get is one statement on the document's shard, and its document key opens as a reader's
does ([sealing](#sealing)). The statement reads the document's head rows by key, each
version's newest. Access is judged on the document's newest head whatever version is served:
it passes the head check as a fetch by address, and its `hidden_visible` lists the passages
shown, so a principal removed from it reads no version. The served version is the current
one (a deleted one too with `include_superseded`), the newest of a `revision`, or the one
live at `known_as_of`, never an erased or withdrawn one. A version's `content_version` is
its writer's clock in nanoseconds, which merges keep, so the version live at a time is the
newest one written by then, unless its newest head row deleted it by then; merges keep only
each version's newest head row, so a restore hides the deletion before it, and a metadata
change of a deleted head dates the deletion at that change. The same statement reads the
served version's segments by `segments`' key. A version whose rows are not each of its
chunks once from 0, or whose document key neither its source key nor a `held_keys` row
opens, reads as missing. The served text is cut of the hidden passages its segments carry,
by their exact spans, as the cell's reads cut a document's (`hidden_text.served`): a passage
is cut unless the newest head shows it or a person's call over HTTP sets `include_hidden`,
which is refused before any read otherwise, and a hidden slide or sheet is kept and listed.
A mirrored copy is served only when the mirror leg's plan admits the stored list of its
newest head's group as a read by address.

An outline reads the current version as a get does, its head check included, and answers
each chunk's window rebuilt from its segments (`segments.window_text`), with its heading
path, level and index and its start, in the chunks main's outline takes
(`document_reads._outline_output`), and the reason of each hidden chunk it shows. A chunk
the original hid is left out and counted, unless the newest head shows its passage, as a
search's head check serves it, or a person's call over HTTP sets `include_hidden`, which is
refused before any read otherwise. A plane outside knowledge asks which of its own documents
have a live head with `shard_reads.live`, judged for no caller: the learnings' check of an
assistant rule reads the rule's `learning://` documents from Postgres and then their heads
(`assistant_learnings.shard_rule_promoted`).

A list is one statement a shard holding the namespace, over heads alone. In key order it
reads `knowledge_content_list_scan_heads` documents' newest heads from its cursor, passes
the live ones (deleted ones too, on request) that pass the head check and `knowledge.list`'s
filters ([filters and orders](#filters-and-orders)), and returns the first page of them with
the window's last key and how many heads it read. The page ends at the least last key of a
shard whose window was full: a page the caller's access thinned answers short, with a
cursor. Each listed document carries its version's chunk count, its first segment's
`chunk_count`, read by `segments`' key.

A grep matches in the process. When its pattern requires whole words, one narrowing
statement a shard reads the postings of those words, under the caller's readable bitmaps as
the lexical leg does, and finds the documents whose postings of one version hold every word
of a branch of the pattern, at most `knowledge_content_grep_candidates` a shard. A posting
is a whole word lowered, while grep matches any substring, so a word of a literal narrows
only when the pattern bounds it by separators on both sides (`shard_reads.grep_terms`); a
pattern with no such word narrows nothing. The postings key holds the term and level before
the document, so a narrowing that resumes prunes only within each term and level's range.
Then a page at a time, of `knowledge_content_grep_page_documents` candidates, one sizes
statement a shard holding them reads their documents' newest heads, checks them, and sizes
each passing one by its version's text length, its last segment's `text_end`, read from
`segments`' key and that plain column alone. A pattern that narrows nothing pages through
every document in key order the same way, each shard sizing its next
`knowledge_content_grep_page_documents` documents, and the page ends at the least last key
of a shard that read that many. The page keeps the documents in key order while their text,
all shards together, fits `knowledge_content_grep_page_chars`, and at least the first, so a
page holds at most that much text, or one document, however many shards it reads; then one
text statement a shard holding a kept document reads the kept documents' newest heads,
checks them again and reads the passing ones' segments, which open under their document keys
([sealing](#sealing)). Each document's served text is cut as a get cuts it and scanned line
by line in key order. No page starts after grep's deadline. The first page's statements and
scan run whatever the clock says, so a call moves past its cursor; every other statement,
the first narrowing too, has the time left as its limit: a first narrowing past it pages
every document instead, and a later statement past it ends the call at the last page read.
The answer names where the next page resumes, by the namespace's id and the document key, so
a grep resumes in place though a namespace it read is left out now.

A list answers in key order, a hash of the address, or in `knowledge.list`'s `ingested`,
`recent` and `stale_since` orders ([filters and orders](#filters-and-orders)). It keeps no
`delimiter`; a grep keeps no path order. The content tier's cutover names these as a wire
break for content namespaces.

### Filters and orders

A head keeps, plain beside its title and tags, the dates and kinds main's `loom.documents`
derives from a version's row and metadata (content migration `022_head_dates.sql`,
`content_cutover.head_dates`): its write time to the second (`ingested_at`), its source's
last change inside [1970, 2100), else its write time (`dated_at`), its creation at its
source (`created_at`, NULL when the source records none), its source's kind and the format
its text was written as. A source's time is read in the common forms main's
`parseDateTime64BestEffortOrNull` reads, each to main's value: a date, or a date and a time
of hours and minutes at least, that Python's `datetime.fromisoformat` reads once the date's
separators and its month, day and hour are written as ISO 8601 writes them and a zone
written `UTC` or `GMT` after a space is read as `+00:00`; an email date; and Unix seconds or
milliseconds. Any other form, though main's parse reads more, leaves the head's `dated_at`
at its write time and its `created_at` NULL. A deleted document's head also keeps when its
deleting head landed (`deleted_at`), which a later head change of the version carries on
while it stays deleted and a restore clears. The cutover and the writer fill them in with
the head's other plain columns. None is content or an identifier, and keeping them plain
lets a list and a search filter and order in their statements, as main does in ClickHouse.
Skip indexes on `tags` and `session_id` (bloom filters of a 0.001 false-positive rate) and
on `deleted_at` (min and max) let those statements pass over granules that hold no match:
over 10^6 heads the bloom filters passed 0.11% of the granules in error.

A list takes `knowledge.list`'s filters as main's list applies them: its tags in any case,
any one or every one (`tags_every`); none of `tags_none` as written; `since` and `until` on
`dated_at`, both bounds kept; an address prefix; with `protected`, the heads a person
protected one by one or a protected prefix of the namespace covers; and `property_equals`,
the documents whose current parse record holds every pair. A deleted document lists with a
chunk count of 0, as main's delete leaves it. A record's properties are sealed on the shard,
so with `property_equals` each shard passes every head of its window, then one read takes
those documents' current records (`shard_parses.records_of`) and the process judges them;
while the page is short and a shard's window was full, the list reads the next windows, at
most `PROPERTY_WINDOWS` of them, and then answers short with a cursor.

A labelled write that moved a document into the namespace's derived shadow left a deleted
head under the namespace. Main's lists leave that tombstone out for every caller
(`documents.judged_and`, `outranked_and`), and so does every list here, whatever its order,
in an org that may hold a labelled row (`documents.judges_deleted_heads`): a round's deleted
heads are judged by the shadow's newest heads at their addresses, one keyed read of the
shadow, and a deleted head is left out where the shadow's is live, or deleted at its version
or past it. A round thinned this way reads on as a property's does. The shadow's head of
another person's kept label set, which main's judgement passes over, counts here too, so
such a tombstone is left out where main lists it; a tombstone whose shadow head has not
landed yet is listed until it lands.

The `ingested` and `recent` orders list newest first by the write time or by `dated_at`,
equal times by address descending, as main's list does, and read a bounded window as the key
order does. One statement a shard reads the newest `knowledge_content_list_scan_heads` head
rows past the cursor's time and address, by that time column alone, then the newest head of
each document they name by key. A document is listed from the window that holds its newest
head's place, between the window's last row and the cursor: one whose newest head sorts
below the window waits for the window that holds that head, and none is listed twice. The
page ends where the first full window of a shard ended, as a key-order page does. The
window's newest heads are read by key once, into a scalar, and a key-order window is read
in the heads' key order, so its grouping stops once the window is read: over 10^6 heads a
key-order page of 50 read 9,000 head rows with the default window of 5,000.

The window's read of a time order is a scan of the time column over every head row of the
namespace past the cursor, as main's list in these orders reads every document row of the
namespace. No projection orders them: a table with a projection takes its deletes as
mutations, where `heads` takes lightweight deletes as patch parts ([partitions and
parts](#partitions-and-parts)). Measured on a test server of 4 cores over 10^6 heads
(1.1 * 10^6 head rows), a page of 50 read 1.5 * 10^6 rows in 0.9 s with a window of 1,000
and 2.5 * 10^6 rows in 2.0 s with the default 5,000, of which the scan was 1.1 to 1.3 *
10^6 rows and 0.35 to 0.65 s. The scan grows with the namespace: at 10^8 heads on a shard
it is about 35 to 65 s a page on that server. A namespace of that size is listed in these
orders from its shards only once a table the writer keeps in time order serves the window.

The `stale_since` order lists the documents with an open mark, the oldest open mark first,
as main's stale list does (`list_living.stale_since_page`): by main's keyset (whether every
open mark sorts last, the oldest open alarm or opening, the address), with main's `cause`
filter of the marks. It takes no `repo` filter: a `repo` list finds its namespaces in main's
open marks (`document_marks.repo_namespaces_page`), which no shard read answers. One
statement a shard groups the namespace's open rows of `document_open_marks` past the cursor
by document, beside each document's newest landed head, and collects one place more than the
page, which says whether a cursor follows, in a scalar subquery, so the marks and the heads
are each grouped once. The places follow main's page (`document_marks.stale_page`) and the
conditions of its documents term (`list_living.Selection.documents_term`):

- a marked document whose head is live or deleted and passes the head check and the prefixes
  takes its place, and serves a row only when the list lists it, so a deleted document keeps
  its place with no row and the page is short while a cursor follows, as main's page drops
  an address with no live row;
- with a filter of the documents (tags, `tags_none`, dates, protection or `property_equals`)
  or a withhold in the namespace, where main's documents term reads `loom.documents`, only a
  listed document takes a place. The list takes none of main's other document filters
  (hidden text, `exclude_replaced`, `mine`, `rests_on`, drafts);
- otherwise, under the plain label condition, a marked address with no document under the
  prefixes keeps its place with no row, as main keeps one with no document row: on a shard,
  an address with no landed head or whose newest is taken back. The cutover copies only the
  marks of documents it copies, so none starts that way. An erased document's marks take no
  place;
- a labelled move's tombstone takes none, as in every list;
- at a derived shadow's address an open row counts only where the list's label scope admits
  its episode (`shard_reads.served_open_term`), so a shadow's stale list takes the request's
  label scope.

Main switches its documents term for the whole list, under a withhold of any namespace it
reads; the twin lists one namespace and switches on that namespace's withhold. A page can
then come back short, or empty, with a cursor where main's holds the next live document:
the page boundaries differ, never the rows.

The cursor is main's keyset, which main's stale cursor encodes.

`deleted_only` lists the deleted documents whose deleting head landed inside the restore
window, newest deletion first (`deleted_at`, read through its skip index), no mirrored copy
(a `source-id:` tag), under `prefixes` alone, with their `source_link` and the fields main's
list of them reads, opened from the sealed rows of the page's documents alone.

A search takes `knowledge.search`'s tags (as written, any one or every one, and
`exclude_tags`), `uri_prefix`, `session_ids`, `source_classes`, `formats`, `since_seconds`,
`since` and `until` with `date` (`content_search.SearchFilter`); a filter with no term is
none. Before its candidate statement, each shard reads which documents pass
(`content_search.narrowed`), beside the query's embeds and the slice plans. The filter's
scan (`kept_sql`) reads the shard's head rows through the key and the skip indexes for the
first `FILTER_SCAN_KEYS` + 1 documents with a live head row that passes the filters,
`FILTER_SCAN_KEYS` being 1,024. It is a statement of its own, refused before it reads when
the indexes leave more than `FILTER_SCAN_ROWS` (262,144) rows to read, and it takes no term
of the caller's access. Each passing document costs the scan a granule of 256 head rows,
since the key orders documents by a hash, and each value the filter names adds the granules
its bloom filter passes in error, about 0.11% of the scope's: over 10^6 heads, a filter of
20 sessions passed 69 of the 3,906 granules (1.8%). So a filter of one tag or session finds
up to about 1,020 documents this way in a scope of 10^6 head rows on a shard and about 590
in one of 10^8, and a filter of 20 sessions is refused past about 1.5 * 10^7 head rows. A
filter on an address prefix, a class, a format or a time has no index, so on a shard of more
than `FILTER_SCAN_ROWS` head rows of the scope its scan is refused.

- When the scan finds at most `FILTER_EXACT_KEYS` (256) documents, a second statement
  (`exact_sql`) reads their newest heads by key and keeps those that are live and pass the
  page's head check, filters included, and the candidate statement scores those exactly, by
  key. The vector leg reads each document's chunks from `vectors` and scores them as
  rescoring does (`vector_codes.exact_parts`), and its rows join the rescored ones before
  fusion. The lexical leg reads their `chunk_terms` rows for every query term, one the
  df-share cap leaves out of the plan too, and a pair read keeps their rows inside its scan,
  a pair's IDF counted from the rarer word. No passing document is left out by a plan made
  for an unfiltered search. `FILTER_EXACT_KEYS` is 256, sized by the narrowing's cost beside
  the embeds: over 10^6 heads on a test server of 4 cores, the scan and the head check took
  36 ms for 30 documents, 158 ms for 300 and 427 ms for 1,000.
- When it finds more, at most `FILTER_SCAN_KEYS`, it found every document with a live head
  row that passes, and each scan of the plan keeps theirs alone before its limit: the vector
  leg's scan of sign codes by namespace and document key, the lexical leg's postings and
  pair reads by the key's first 8 bytes. So each leg keeps as many rows as an unfiltered
  read, every one of a passing document. The lexical leg reads the plan's words alone, so a
  word the df-share cap leaves out stays unread, as in an unfiltered search. The shard also
  reads, for each namespace, the share of its first `FILTER_SAMPLE` documents in key order,
  a uniform sample, whose newest head passes, each namespace's window a read of its own in
  key order of about 2,000 head rows. The vector leg's probes, each slice by its namespace's
  share, and the lexical leg's budgets, each namespace's readable share scaled by its own,
  widen by the inverse of that share, up to `knowledge_content_lexical_widen_max` times, so
  the trained lists and the postings that hold the passing documents past an unfiltered plan
  are read. A document whose newest head fails the filters while an older live head row
  passes can be a candidate, which the page's head check leaves out.
- Otherwise, when the scan found more than `FILTER_SCAN_KEYS` documents or was refused, the
  shard reads the same sample and widens the same reads, and each leg also keeps its plan's
  best rows that many times over, by the shard's smallest share, then keeps those of
  documents whose newest head passes. A widened read samples the passing documents'
  passages: for a filter that passes a share `f` of the documents independently of the
  query, each leg keeps about `min(1, 8f)` times the candidates an unfiltered read keeps, so
  it finds the passages main's exact scan ranks first while they lie within that depth. A
  broad filter, `f` of 1/8 or more, keeps a full depth; a selective one the scan could not
  resolve keeps few passages or none: a prefix that keeps 30 of 10^6 documents is read at a
  sample share of 1/1024, 8 times the depth, and keeps about 2.4 * 10^-4 times an unfiltered
  read's candidates. The answer's coverage names those namespaces `filter_unscanned` when
  the scan was refused and `filter_widened` when it found more than `FILTER_SCAN_KEYS`, each
  reason in an entry of its own beside the answer's other coverage.

Measured on one shard of 10^6 one-chunk documents with vectors of 128 dimensions, on
ClickHouse 26.12 in a container of 4 cores and 3 GB with its data in memory, over 100
queries a row: each leg's recall is of the passages main's exact scan of the passing chunks
ranks first, and the candidate statement's time is its median. The vector leg keeps 2,000
rows a shard on a search that spans one or two, and 200, its least, on one that spans 20
shards or more. The two sampled rows of 1,000 documents were measured with the scan's
bounds set to 0, as after a refused scan.

| Documents that pass | Path                   | Vector leg keeps | Vector recall @10, @50 | Lexical recall @10, @50 | Candidate statement |
| ------------------- | ---------------------- | ---------------- | ---------------------- | ----------------------- | ------------------- |
| 256                 | exact                  | 2,000            | 1.00, 1.00             | 1.00, 1.00              | 140 ms              |
| 256                 | every passing document | 2,000            | 1.00, 1.00             | 1.00, 1.00              | 116 ms              |
| 1,000               | every passing document | 2,000            | 1.00, 1.00             | 1.00, 1.00              | 173 ms              |
| 1,000               | every passing document | 200              | 0.98, 0.91             | 1.00, 1.00              | 165 ms              |
| 1,000               | sampled                | 2,000            | 0.54, 0.24             | 0.62, 0.12              | 1,087 ms            |
| 1,000               | sampled                | 200              | 0.13, 0.03             | 0.62, 0.12              | 841 ms              |
| 10,000              | sampled, scan refused  | 2,000            | 0.99, 0.71             | 1.00, 1.00              | 1,037 ms            |
| 10,000              | sampled, scan refused  | 200              | 0.94, 0.28             | 1.00, 1.00              | 907 ms              |
| 100,000             | sampled, scan refused  | 2,000            | 1.00, 1.00             | 1.00, 1.00              | 1,037 ms            |
| 100,000             | sampled, scan refused  | 200              | 1.00, 1.00             | 1.00, 1.00              | 865 ms              |

The narrowing took 62 ms for the scan and 133 ms for the head check of 256 documents, 145 ms
for the scan of 1,000 and about 31 ms for the sample. The exact statement read 70,403 rows,
one keeping 1,000 passing documents 317,957, a sampled one 3.0 to 3.7 * 10^6 and an
unfiltered one 1.05 * 10^6 in 280 ms. A sampled read costs about a second on this server,
since each leg reads by key the newest heads of every document its widened plan ranks, to
keep those that pass.

Whether a shard scores exactly, keeps the passing documents or widens is decided by the
documents that pass the filter, readable or not, as the term statistics the lexical leg
plans by count documents a reader may not read. So a namespace named `filter_widened` says
that more than `FILTER_SCAN_KEYS` of its documents on a shard pass the filters, not that the
caller reads them; the caller's access is applied to the exact documents before they are
scored, so none of their candidates is one the page would refuse.

A shard whose narrowing read fails or runs past the cut-off is sent no statement, and the
answer's coverage says so as it does for a failed or late plan. The page's head check
applies the same terms to the head it serves, so a posting key shared by two documents or a
head that changed since the candidate was read is left out there. A filtered search takes no
sample of the recall check, whose exact read takes no filter. Under `date: created` a
document that records no creation is left out in the statement; main's read leaves it out at
the page and counts it in `trimmed.no_created_at`, which the shard's answer does not count.
`lexical_only` embeds the query under no model, so the lexical leg alone ranks, as main's
`search_mode: lexical` does, and names no namespace as waiting on its vectors.

## Heads by address

`server/knowledge/store/shard_heads.py` answers `heads`, `head_lists`, `head_revisions`,
`head_hashes` and `serving` with the signatures and answers of their `pg_documents` twins
over the shard's `heads` rows, for the content tier's cutover to point their readers at. A
read by address sends one statement to each shard holding one of the sources asked, the
shard its writer bucket names, which reads their head rows by key beside the namespace's
`placement` row. A restoring namespace refuses with 503 rather than answer without its
heads, and a namespace an erasure is dropping with ERASURE_RUNNING (409), as its writer
refuses them. A head is the document's newest row that is not `withdrawn`, deleted ones
included. An erased document has none, as an erasure deletes its twin's head, nor has a
taken-back one. No head is owed, since a batch's rows are in place once its head insert is
acknowledged. A shard keeps no plain measure of a version's text, so `head_revisions`
answers `text_bytes` 0, and `head_lists` reads each live head's group's stored list in the
same statement. A head serves its own version's segments, so `serving` answers the head's
revision and version as its chunks'. No reader pages every head of the deployment or counts
a namespace's heads: the readers that do on the cell, `restore_reconcile` and the export and
inspect checks of owed publications, check what Postgres still owes ClickHouse, and a shard
owes none.

`server/knowledge/store/shard_documents.py` answers the title projection, list projection,
text read, ordinary families and mirrored-copy listing of `source_documents` for content
namespaces, in the shapes its Postgres reads answer: each reads the head and, for text,
`shard_segments.text_at`, and the listing pages the bound mirrors' live copies in the
Postgres listing's order, one statement a shard holding a bound mirror
(`shard_heads.mirror_copies`).

## Sync state

`server/knowledge/store/shard_sync.py` keeps a source's sync state with the signatures of
`pg_cursors` (`details`, `get_many`, `members`, `entries`, `put`, `copy_page`). The head
of each (org, consumer, namespace, scope) stays a row of `loom.cursors`; each entry of a
map the head keeps by document is a row of the namespace's `sync_entries`, keyed by the
head's source id, consumer, scope, map and entry. A writer's batch inserts a turn's entries
after its heads (`entry_rows` builds them), and `put` writes the head alone once the batch
answered, refusing a row with members: a cursor never passes an entry that did not land.
An entry the head no longer holds is a row with an empty member. A read takes each key's
newest row by `ins_time` over every shard of the namespace and passes over an empty one.
`copy_page` inserts the heads Postgres does not hold yet, their members on their
namespaces' shards and the copy's record in one Postgres transaction.

## The twins of main's other reads

Beside [get, list and grep](#get-list-and-grep) and [heads by address](#heads-by-address), a
content namespace answers main's other Postgres-mode reads of a document's rows, each with
the signature and answer of its twin on main for the same documents, for the content tier's
switch to point its readers at. No op, worker, boot step or CLI command calls them yet, and
ClickHouse-only and Loom Lite never do. Each statement goes to every shard holding a
namespace it reads, beside the namespace's `placement` row, over the key range each shard
owns of a spread namespace (`vector_codes.owned_term`), and refuses a namespace it left out
as its writer refuses it (`Read.refuse_left_out`).

`server/knowledge/store/shard_tables.py` reads a per-document table's rows, each beside its
document's newest landed head, the newest head row that is not `withdrawn`, when that head
is live, or deleted too for a read that serves deleted documents. A row opens under the
document key of the version it was written or carried for, read off that version's newest
landed head row while that row serves the version (live, superseded or deleted): a version
an erasure or a takeback ended is not read, though a takeback's head row keeps its key, so
none of its rows is returned, and neither is a row of a document with no live head. The
heads read are those of the documents the table's rows name, after the rows' filters on
their plain columns, and a read of some addresses reads their rows and heads by key
(`content_seal.doc_address`). A row's text columns are sealed ([sealing](#sealing)), so each
read runs its filters on plain columns on the shard, a row's match with its head (a map at
the head's revision, a parse record current for its text) and a page's address included, and
those on a sealed one, such as a map's recording link, a parse record's sections or a
document's metadata, in the process, where main filters in ClickHouse: such a read opens
every row past its page's address. `shard_turns` holds the twins of `discussion_turns`'
reads, `shard_parses` those of `document_parses`, `shard_links` those of `document_links`,
`shard_marks` those of the open marks, `shard_facets` those of an item's facet values, its
derivation record and the masking pass's values (`field_classes.item_values`),
`shard_items` the witness candidates and a writer's derivation records, and `shard_anchors`
an outline's anchor rows and a list's or a search's tracking sections. A read by key that
main runs whatever its document's state (a get's marks, edges, maps, facets and parse
records, a list page's records) reads documents whose newest head is live or deleted, so an
erased document's rows are in none of them. A writer's derivation records of a prefix
(`shard_items.derivations_by_prefix`, `derivation_totals`) read the namespace's
`item_derivations` rows under it, a scan of the namespace's range, and the heads of those
rows' documents alone, by key. A list row carries the properties and warning counts of its
live record as main's list reads them (`shard_parses.page_parses`, then
`anchor_views.warning_counts`). `tests/unit/test_shard_read_ledger.py` lists every public
read of the modules that read these tables, a function that runs a statement or builds one
another module nests in its own, each with its twin or the reason it has none, and fails on
a new one with neither. These answer in another form than main's:

- A source's change mark (`shard_turns.source_max_version`) is a number of its documents'
  head rows, their count and their hashes summed, not their highest version: copied heads
  keep no writer clock of main's, while a write, a delete and a restore each land a head
  row, so an unchanged mark still says none of them happened, whatever the shards' clocks. A
  merge changes it too, which costs its caller one more read, and only equality compares two
  marks. A caller that kept main's mark reads the source once more.
- Main nests the documents another replaces in the statement that lists documents
  (`document_links.replaced_targets_sql`); `shard_links.replaced` answers their addresses,
  for the list to leave out. An edge sits on the shard of the document that declares it, so
  a read by target reads every content namespace of the org through the reverse rows' target
  range, as a whole-org search does. A namespace such a read leaves out refuses it only when
  the caller reads it (a target's namespace, or one the caller's scopes read); another's
  edges are passed over, as a whole-org search passes over its passages.
- The term statistics count the chunks `term_df` counts (below), not every live chunk with
  text as main's do, and the postings report counts an access list's namespace, whose
  postings a shard keeps, where main's counts none of its chunks. The org's report passes
  over a namespace it leaves out, which refuses only a report of that namespace alone.
- `shard_items.witness_candidates` pages by the shard's key, not by address. A statement
  reads a window of the next head rows on each shard past a `(ns_id, doc_key)` cursor in
  key order, which stops at the window's last, then the newest head of each document they
  name, so it reads that many head rows and those documents' other versions on a shard,
  never the namespace's range. It keeps the passing documents up to the least last key of
  the shards' full windows, and a call reads the next windows until it holds `n` or the
  heads end, the first window 1,000 head rows and each next one twice the last, up to
  64,000. So a page is short only at the end, as main's is, and a narrow filter costs a
  call the head rows main's statement scans, in statements of bounded size. A withhold is
  judged on each head's address and tags (`Withheld.head_terms` of the withhold ahead of
  the legs), where main's native withhold reads `loom.documents` and holds an address that
  any of its rows tags, an older version not yet merged away included: the twin's
  candidates are main's and those whose newest head no withheld tag marks. A head carries
  no mirror's access keys, so a read of mirrors does not narrow by the reader's keys: it
  keeps more candidates, which the reader's check decides.
- A text facet's value is a keyed HMAC on a shard, with the value sealed beside it, so a
  facet read opens every value of the items it reads and orders them in the process.
- A joined read returns rows, not aggregates (`shard_tables.joined`), so
  `shard_items.derivation_totals` sums the records it reads and `shard_anchors.tracking_of`
  groups a section's anchors in the process, where main aggregates in ClickHouse.

`server/knowledge/store/shard_terms.py` answers `knowledge.app.bm25`'s corpus size, average
length and document frequencies, `chunk_terms.ranked` with its keys, and
`chunk_terms.postings`' report from the shards' `term_df`, postings and heads, not the
rollup a content search reads ([term statistics](#term-statistics)), which trails them by a
refresh. `term_df` counts a chunk while its version is live, namespace-wide and visible and
its document carries no label ([postings and term counts](#postings-and-term-counts)), so a
version an erasure, a delete or a later version ended is not counted, and a namespace that
holds hidden chunks, documents of a group that is not namespace-wide or labelled documents
answers another corpus size, average length and document frequencies than main's, as a
content search's statistics do. Postings stay until the daily step deletes them, so the
ranking keeps a posting only where its version is its document's newest landed head and that
head is live: a masked or erased version is never returned. Its scores are main's BM25 for
the same postings and statistics (`bm25.term`); ties go in key order, not main's version-id
order. The report counts each namespace's chunk rows and its chunks with a vector under the
served model, which a shard holds cut to the content width under the namespace's serving
model (`prefix:<dims>:<model>`).

`stack_knowledge.content_collect` is the stack's knowledge read of a content namespace, as
`collect` is of the cell's: under a marked plan it searches the namespace and the mirrors
its sources' copies are in (`ReadPlan.sources`) by the vector leg alone, as `content_ranked`
reads the namespace, and the search judges each mirrored copy by the plan as it reads it
(`access_scope.shown_sources`), so no proof is kept to check again. It chooses passages as
`collect` does, and reads each copy's source state off its live head in place of main's
document row (`content_hit_documents.content_source_states`, one read by key).

A decided assistant rule whose document has no head in Postgres, which main's served check
finds in `loom.documents` (`pg_learnings.rule_promoted`), gets a head before its namespace
is copied ([the cutover copy](#the-cutover-copy), step 0), so
`assistant_learnings.shard_rule_promoted` finds its head as any other rule's.

## The cutover copy

`server/knowledge/app/content_cutover.py` copies a Postgres-mode org's documents from main's
tables onto content shards, one namespace at a time, and verifies each;
`server/knowledge/app/content_cutover_run.py` then waits for a base backup of every shard
that holds the copies and drops what the cell kept of them ([the run](#the-cutover-run)). No
path calls either yet. For a namespace it:

0. gives each live document main keeps in ClickHouse with no head in Postgres a head at its
   newest row (`pg_documents.first_heads`), reading the namespace's live addresses
   `content_cutover.HEADLESS_PAGE` (10^4) at a time, before the placement, so a
   10^8-document namespace takes about 10^4 reads, and the rows of those with no head a page
   of `content_cutover_page_documents` at a time, one statement each, as the copy reads
   texts. Main's reads serve such a document from ClickHouse, as the served check of a
   decided assistant rule whose document has none does (`pg_learnings.rule_promoted`); step
   2 copies only documents with a head and the run drops main's rows, so without one it
   would be served nowhere. A document whose address, keys or revision Postgres cannot store
   stays headless and is not copied, one whose `doc_id` the erasure evidence names is left,
   and a head a writer committed first is kept. It waits for the namespace's lock within
   `pg.bound_lock_waits` and stops the run past it;
1. makes its directory row, which names the served embedder's vectors cut to the content
   width (`settings.content_provider_model()`), whatever `content_embedding_model` names, or
   sets a row a stopped copy made to that model alone when it names anything else (another
   model, a switch, or a retired model), and inserts its `placement` row;
2. copies its documents in address order, `content_cutover_page_documents` at a time. A
   document's head becomes a head at epoch 0 at main's version, `live`, or `deleted` for a
   deleted document, written at its commit's time. It holds the chunks it serves: those of
   the version its commit recorded (`chunks_version`), else of the newest version at or
   below its own, so a metadata edit, a list refresh or a delete's tombstone, which commit
   no chunks, holds the chunks it kept. Each version main keeps below that one becomes a
   `superseded` head at its own version, written at its chunks' time; a version between the
   two was never served and is not copied. The head's segments are cut from its text by its
   chunks' windows, the marker lines blanked as the chunker blanks them, so its chunk
   boundaries and its vectors stay valid. A superseded version is rebuilt from its chunks,
   and a hidden chunk of a rebuilt version keeps its passage over its whole window. Live and
   deleted heads get vectors of record, read where main keeps each chunk's vector
   (`loom.chunk_ivf`, or the chunk row in a derived shadow): its first 1,024 coordinates
   (all of a narrower one) renormalised as int8, inserted in content version order within a
   page. Superseded versions get none, and no vector main holds is embedded again. Live
   heads get postings, pairs, `chunk_terms` rows with the keys of main's chunk rows, queue
   rows for chunks main never embedded and the access groups they name. A document is sealed
   under its source: a mirrored copy's by its `source-id:` tag or the `#<id>` its address
   ends in, any other by its `source:<name>` tag, an inactive source or one being deleted
   included, so that source's removal reaches it; else under the direct writes' source. Each
   version is sealed under a new document key wrapped by its source's key, the head's
   metadata, description and change note in its `enc`. A superseded version carries the
   head's title, tags, metadata and description, as main's history read serves them, under
   the writer and class its chunks name, and no change note. Where a head's segments hold
   main's text, the head holds the hash of that text, or none where main's row was stored
   without one; a deleted head with no chunks under the served model (a tombstone whose
   versions the retired purge deleted) keeps main's hash. Any other head, such as a live one
   whose chunks under the served model are missing or hold other text, is left out with its
   document's versions, and once every page is copied `CutoverMismatch` names how many were
   and the first of them, up to five, within the bound on listed names, and the namespace's
   copy stops there. Then it copies the rows of each per-document table the guard names
   (`CARRIED_TABLES`, [stale readers](#stale-readers)), `content_cutover_page_members` at a
   time in the table's sort key order, a page ending after every row that ties its last
   one's key. A row goes under the copied version of its document that it names
   (`doc_version`), else the newest at its revision, else the newest; each text column
   sealed under that version's document key at the row's place, a turn's speaker keys and a
   text facet's value as keyed HMACs under the org's speaker key, and the label columns its
   shard table leaves out dropped. A row of a document with no copied head is left out. The
   dataset catalog is copied as `datasets.at_version` reads it: the rows of
   `loom.knowledge_datasets`, its authority, each replaced by the `loom.datasets` row of its
   key where that one's version is newer, then the `loom.datasets` rows whose key Postgres
   does not hold, so an approval whose best-effort projection failed is carried;
3. copies the source sync consumer's members into `sync_entries`,
   `content_cutover_page_members` at a time; the heads stay in `loom.cursors`, and a head
   whose source id is no UUID keys no entry;
4. trains each slice above `content_exhaustive_rows` from a sample of its vectors
   (`vector_training.train_uncoded`), codes every live vector (`vector_training.cover`),
   recomputes the trained centres from their lists' rows, and rebuilds the bitmaps with
   their counts;
5. recounts `term_df`, up to `knowledge_content_recount_now_concurrency` term ranges at once
   (see [restore](#restore)), and writes its rollup;
6. carries what holds keep and originals. Each hold active on main gets its key; each copied
   version a document target names gets its `held_keys` row, and each source key a source or
   repository target keeps is wrapped under its hold's key ([holds on content
   shards](legal-holds.md#holds-on-content-shards)). Every original main's catalog holds of
   the namespace is read whole from main's store (`loom.document_blobs` or the bucket object
   its `location` names) into `document_blobs`, sealed under the namespace's source-0
   sealing subkey, naming the uploader of its oldest upload record; an original no stored
   version or head names while a hold of the namespace is active, which main keeps while any
   hold is, goes instead once under each active hold's key (`content_seal.hold_sealing_key`)
   with that hold's number, so the release of one hold leaves the others' copies. An
   original whose bytes main's store does not hold whole, or that no longer hash to its sha,
   raises `CutoverMismatch`. Each `waiting` row in `loom.erasure_hold_waits` of a user's, a
   namespace's, a list's or a label reach's erasure (`content_holds.SHARD_SCOPES`) becomes a
   `hold_waits` row per (hold, erasure, document) naming its `scope_type` and, but for a
   user's, the versions the shard's release leg ends ([erasure](#erasure)): those a label
   reach's row names, and for a namespace's or a list's each version the copy wrote of the
   document, which the cell's release takes whole. A version written on the shard after the
   copy is no erasure's and stays. The rows go in by document address,
   `content_cutover_page_documents` documents at a time. Main's row stays `waiting` until
   step 9, so a shard rebuilt before its backup verified reads it again. A waiting row no
   shard's release leg would finish raises `CutoverMismatch` before step 1 places the
   namespace, since step 9 would write it done with its erasure never run on the shard's
   copy: a row that names no hold, which a restore's record writes for a document no active
   hold covers; a speaker erasure's, as no content shard runs a speaker step yet; and a
   label reach's at an address with held drafts (`label_reached_drafts`), whose drafts stay
   in main but whose row also names the held versions, which move to the shard. The
   namespace is copied once the cell's release has run the row on main, which for a row that
   names no hold is its next pass and otherwise the hold's release; until then the copy's
   end is not recorded and the deployment does not serve ([the run](#the-cutover-run));
7. verifies the shard against main, whose rows the copy counts by reads of their own: the
   heads by state, a checksum of each live and deleted head's key, version, state and main's
   hash of its title and text, the documents, the segments (each copied version's chunks),
   the vectors by model (the chunks of the live and deleted heads that hold one), a code row
   for each live one, the members with text of each sync head copied, each per-document
   table's rows less those left out, the originals with their bytes, the waits by scope, and
   that no version a document target names lacks its `held_keys` row and no kept source key
   lacks its hold's wrap; a difference raises `CutoverMismatch`. Where step 2 gives a head
   the hash of the text it holds, the checksum checks that text. The namespace's progress
   row in `loom.cursors` then reads `done`, and a later run skips it.

A namespace whose directory row a stopped copy made is copied again from the start: its rows
on the shard are deleted first, and a row that names anything but the run's model alone
(another model, a switch, or a retired model) is set to the run's model alone
(`content_directory.set_models`), so a namespace refused under one served model copies under
the next. That write compares the row it read, and a row another writer changed meanwhile
ends the run. An org's cutover (`cutover_org`) copies its namespaces in name order. A
namespace whose copy raises `CutoverMismatch` does not stop the others: its refusal is
logged as a warning when it is found, and once every namespace is tried, one
`CutoverMismatch` counts the namespaces that did not verify and names the leading ones,
within the bound on listed names, so a single run finds every namespace to fix. Any other
failure ends the run at once. ClickHouse-only and Loom Lite never run it.

A `done` mark holds only while main takes no write. A run that fails before the copy ended
leaves the marks of the namespaces it verified, so main must take no write before the next
run, or that run must clear the org's marks first: a namespace marked done is not copied
again, and its shard copy would miss what main took in between, such as a fix of main's data
made by serving the previous release again. The copy's end is final. From then on the
deployment may serve, and its shards hold writes main never saw: main's tables are history,
the previous release must not serve again, no mark is cleared, and no run copies again. A
namespace the deployment makes after the end lives on its shard alone.

### The cutover run

`content_cutover_run.copy` takes every Postgres-mode org through the copy under the
`content-cutover` lease and inside the guard's `migrating()`: the part that must end before
the deployment serves. The copy's end is final, so `copy` reads it first without the lease,
and a copy after the end, such as a later boot's, takes no lease. While another process
holds the lease, it waits until that one records the end or lets the lease go, so of
processes that start together one copies and the others wait. `content_cutover_run.run` runs
`copy`, then steps 8 and 9 under the lease taken again; a second run that finds the lease
held past the copy raises `LeaseBusy` at once. Each step records its end in `loom.cursors`:
the namespaces verified, when the copy ended for every org (recorded only once every org's
namespaces verified), each shard's verified backup and step 9's end, so a run stopped
anywhere starts again where it stopped. A run after the copy ended copies nothing and
refuses nothing at the copy, and goes on to steps 8 and 9. It returns only once they end,
and they can take long or refuse: step 8 waits up to two backup intervals for each shard's
backup and stops on a lost shard (`ShardLost`) or a wait that gives up (`CutoverRefused`),
and step 9 refuses while it cannot run. So only the copy comes before serving: the
deployment serves once the copy's end is recorded, when the shards serve every namespace,
and steps 8 and 9 run beside serving, their refusals stopping none of it. A namespace that a
document head or a sync member of main names with no verified copy then (`store.unverified`)
can only follow a broken rule, such as a cleared mark or a write the previous release served
on main. Step 9 refuses while it is there, naming it, and main's tables stay: main may hold
documents or sync state of it that no shard holds, so no step marks it verified and step 9
never drops main's rows of it. No step clears it, so the refusal asks the operator to report
it to Loom's maintainers on the bug form (`loom report --open`), the names redacted if they
are private. Erasure still reaches main's tables while they stay, so an erasure acknowledged
after the copy removes its rows from them too. Under ClickHouse alone the run sends no
statement.

8. For each shard that holds a copied namespace, it checks that the shard still holds the
   namespace's `placement` row, then waits for a backup that started after the copy ended,
   or after the shard's last restore ended: on ClickHouse Cloud the service's next scheduled
   backup, verified by its record in the Cloud API (`clickhouse_cloud.backups`, status
   `done`); elsewhere a backup the run starts under the shard's backup lease as the backups
   worker does ([backups](#backups)), verified by its listing at the destination
   (`content_backups.backed_up_since`). It checks the `placement` rows again once the backup
   completed: rows held both before the backup started and after it completed are in it. A
   wait gives up after two backup intervals. The copied rows went through no batch, so until
   this backup the shard holds their only copy.
9. It refuses before the copy ended for every org, while a namespace that a document head or
   a sync member of main names has no verified copy, or while a shard that holds copies has
   no verified backup. A namespace made after the copy ended holds no rows of main's and is
   not waited for. Otherwise it writes done each of main's waiting erasure rows whose waits
   the shards hold, deletes each migrated namespace's originals from main's store
   (`blobs.delete`), deletes their documents-class rows from every census table that keeps
   other classes beside them (the cell tables with a `vector_class` column, such as
   `loom.vector_centroids`), empties every table of the guard, deletes each org's document
   content keys from `loom.content_keys` and drops the Postgres tables content shards
   replace (`store.DROPPED_PG`). A run stopped after the drop does the rest again.

A shard lost after the copy and before its backup verified stops step 8 with `ShardLost`:
one that answers without its database, its `placement` table or a copied namespace's
`placement` row, whether the process connects to it first or was connected. Any other
failure of that read, such as a timeout, ends the run, which is run again.
`content_cutover_run.rebuild` brings the shard back as a whole shard's restore whose base is
main's tables, which no statement writes after the copy (`content_restore.Base`): its
namespaces go `restoring`, the copy runs again onto a new database, then the batch logs and
the erasure ledger since the copy ended replay by the restore's rule ([restore](#restore)),
and the namespaces serve again. It holds the `content-cutover` lease, so no run verifies a
backup or drops main's tables meanwhile. It is refused once the shard's backup verified,
once step 9 dropped main's tables, or once less than a day is left before the batch logs,
kept `BATCH_LOG_DAYS`, may drop a row written since an hour before the copy's end: the
rebuild leaves itself a day to copy and replay. The shard is then restored from a backup
that started after the copy's end; a restore refuses an older one, which lacks the copied
rows. With no such backup, no restore brings back every write the shard took since the copy.
A rebuild stopped midway is its restore's open run, which a restore from a backup does not
take over. Run again, it goes on where it stopped: one that has not finished copying onto
the new shard (short of its `restored` step) needs the same day, and one past that needs
only that the batch logs still hold that row. Otherwise its refusal names the run.

## Stale readers

Under the Postgres authority a namespace's documents live on its content shards, and main's
tables of the same rows stay in the cell's schema with no rows: a reader that still named
one would answer empty. `server/core/shard_replaced_tables.py` holds those tables,
`GUARDED`: every cell table that heads, segments, the vector tables, postings and `term_df`
replace, and every per-document table that moves whole to a shard. The link tables are not
in it, since only their rows derived from a content document move.

`shard_replaced_tables.guard` is a statement guard of the ClickHouse client. It refuses,
with `ContentTableInPostgresMode`, a statement or an insert that names a table of the set in
the cell's own database, by the `loom` alias or the configured name. A shard's statements
name their tables without a database and run in the shard's, so it never matches them. No
mode registers it yet: the change that moves every document reader and writer onto the
shards registers it, with a unit test that fails on a reference to these tables outside a
ClickHouse-only module. That test is the gate, and the guard a backstop: a reader that
catches every exception logs the refusal and answers as it does for any failed read.

Inside `shard_replaced_tables.migrating()` the guard passes every statement. The cutover
copy and the first Postgres boot's one-time steps (`boot.carry_moved_queues`, at boot and in
`loom migrate`) run there, since they read these tables before the deployment serves. The
schema migrations go through the migration runner's own client, which the guard does not
see.

Every run-time listing of the cell's tables that sends a statement to what it lists leaves
out `shard_replaced_tables.guarded()`, the registered guard's set: org deletion, `loom
backup`, the sign-up and namespace probes, the cell scan, the cell move's removal and the
usage readers. `tests/unit/test_shard_replaced_tables.py` holds each to it, and fails on a
new module that lists the cell's org-keyed tables without reading it. An absorb lists and
copies through raw drivers, which the guard does not see, so its list keeps every table.
With no guard registered, as in ClickHouse-only and Loom Lite, the set is empty and every
listing keeps every table.

In place of these tables, the in-use checks of a name and of an org
(`steps_pg.pg_holds_namespace`, `steps_pg.pg_holds_org`) read the keys a namespace's
documents are sealed under, `loom.content_source_keys`: a name whose documents live only on
its shard stays held until its erasure deletes them. The org check counts any row, so the
keyless row an erasure keeps as its count holds the org until the org is deleted. Neither
check reads the directory row, which outlives the name's content.

## The recall check

The recall check (`server/knowledge/app/recall_check.py`) measures what probing costs a
slice's searches, and raises a slice's probes where its searches miss. Each process samples
the searches it serves by request id, hashed under a key of its own so that a caller cannot
choose to be sampled: `content_recall_sample_share` of them, about 10 a shard a day at the
search rate the design plans for. A sampled search offers each slice it probed
(`recall_check.offer`); a slice read whole, a mirror namespace's slice and every slice of a
search a mirror leg marked are not kept. A sample holds the slice's model and probes, the
query's vector, the caller's access, the slice's rescored candidates and the search's 10th
best rescored score over every slice. It stays in the process's memory and is never written;
a process keeps at most `content_recall_pending` of them, and the slices past it are not
checked.

Off the request path, one at a time, the process ranks each sample's exact top 10 on the
shard's search service: the best of the slice's `vectors` rows under its model whose code
row the caller's bitmaps admit, as the leg tests them, by the query's int8 dot product. One
statement (`vector_codes.truth_sql`) ranks the slice's best `content_recall_truth_rows` rows
with a top-N sort and tests only those against the code rows the bitmaps admit, so its
memory follows the rows it ranks and not the slice; its scan still reads every row of the
slice, under a deadline of its own, `content_recall_truth_seconds`, since a search's read
deadline is far shorter than a large slice's scan. A sample with fewer than 10 readable rows
among those ranked, or past the deadline, is not counted, and a caller the bitmaps count no
readable row for ranks nothing. It runs on `content_recall_truth_threads` threads, with the
default read settings and `read_from_filesystem_cache_if_exists_otherwise_bypass_cache`, so
it fills no filesystem cache, though the marks of the parts it reads load into the mark
cache as any read's do, and with `LOG_TEXT_CUT`, since its text carries the query. Of those
ten, the search's top 10 should have held each that scores at least its 10th best: a row
that other slices' better rows kept out is not a miss of this slice
(`vector_lists.recall_counts`). The process adds to the slice's `metering` rows of the hour,
on the writer service, the sample (`recall_samples:<model>`), those rows
(`recall_wanted:<model>`), the ones the search rescored (`recall_hits:<model>`) and the
probes it read (`recall_probes:<model>`), under the slice's model, and nothing else. A
sample that should have held none is not counted.

The `content_recall` worker runs once a day under the Postgres authority. On each shard's
writer service it reads each active slice's counts under each model of the last
`content_recall_window_days`, those since that model's newest complete row and probes mark
were last written (`vector_codes.recall_windows`), and judges only the window of the model
the content directory names as the namespace's serving one. A slice with at least
`content_recall_min_samples` samples whose recall@10, hits over wanted, is below
`content_recall_floor` gets a probes mark of that model of its samples' mean probes times
`content_recall_probe_growth`, rounded up and at most its lists
(`vector_lists.raised_probes`). A slice whose samples already probed every list is not
raised: more probes cannot find more there. A search probes at least that many of the
slice's lists ([the vector leg](#the-vector-leg)) while that model serves, and the slice's
next training check trains it again once ([training](#training)); the mark stays until a
training its growth makes due clears it. A raise starts the model's window again, so a pass
run twice raises once, and two runners at a handover of the workers lease ([background
workers](failure-and-recovery.md#background-workers)) write the same mark, of which the
slice keeps one. The worker writes nothing but the marks, which its next pass computes again
from the counts. A suspended org's slices are left as they are.

The samples bound which slices are judged. At about 10 samples a shard a day, a window holds
about 300 a shard, so a slice with under about 1/15 of its shard's sampled probing searches
gathers too few to be judged and keeps the probe table's probes; the pass counts those
slices in its `unjudged` outcome.

## The content embedder

`content_embedding_provider` `compatible` sends content embedding to the OpenAI-compatible
endpoint at `content_embedding_base_url`, with `LOOM_CONTENT_EMBEDDING_API_KEY` when set,
through the client of any compatible endpoint (`server/embedding/compatible.py`).
`content_embedding_model` then names the endpoint's model, which answers at its native 1,024
dimensions. Content embedding reads both only under the Postgres authority, with the content
model: a placement, and a boot whose cell has content namespaces, refuse an empty model, a
prefix label, a missing URL or one that is not an HTTP(S) API root without credentials,
query or fragment, and a URL set while the provider is empty. The outbound host check reads
the URL whenever it is set; the gateway check, the model endpoint posture and the residency
places count it as a model endpoint only with the provider `compatible` under the Postgres
authority, where content embeds there. `content_embedding_max_input_tokens` states the
model's context, as `embedding_max_input_tokens` does for the embedding endpoint. Loom
counts with cl100k and keeps 80% of it: a query is cut, windows are bounded and a longer
chunk is refused by that count. A text the model's own tokenizer splits into more than 1.25
times as many tokens still passes, and an endpoint that truncates, as the chart's does,
embeds its head. Empty, content embeds with the embedding provider's prefix, the default
until the answer-quality and cost gates pass ([the cost
check](../benchmarks/running.md#self-hosted-embedder-cost)). The chart's regional embedder
serves such a model ([content embedder](../operations/kubernetes.md#content-embedder)).

- The service batches the calls of every process and org at once, keeps no state and logs no
  input; Loom's query cache is keyed by org (`server/embedding/_cache.py`), so no org is
  served a vector another org's call cached, or learns that another embedded the same text.
- A search over memories and documents sends its two embeds at once: the embedding
  provider's for memories and the endpoint's for documents. Each client counts its wait as
  provider time, and overlapping waits count once, apart from Loom's own time. With the
  endpoint unavailable the search keeps its memories vector and has no documents vector, so
  only the documents' vector leg is lost; a failed memories embed fails the query and
  cancels the endpoint's call.
- The endpoint down answers `PROVIDER_UNAVAILABLE` after the retries of
  `embedding_retry_total_s`, or `RETRY_BUDGET_EXHAUSTED`, its kind, once the process's
  retries pass their share (`upstream_retry_budget_ratio`); nothing is cached.
- An answer must name the model sent, or the call answers `PROVIDER_UNAVAILABLE` and
  nothing is cached: a server of other weights answers any model name it is sent, as one
  rolled to a new revision does for a replica still on the old one, and its vectors would be
  stored and cached as the old model's.

## A change of model

A change of `content_embedding_model` is a new embedding space beside the old one, one
namespace at a time (`server/knowledge/app/model_switch.py`). A process embeds the prefixes
of its one served model and, when content embeds with one, the endpoint's model
([the content embedder](#the-content-embedder)). Switches run a few at a time, and each
re-embeds its namespace's chunks, so the last namespace waits about as long as a re-embed
of the whole cell.

`content_embedding_previous_model` keeps the old model's queries meanwhile, after a change
of the endpoint's model or revision or a move from the endpoint back to the prefix. It names
the endpoint model the namespaces served, embedded by the endpoint at
`content_embedding_previous_base_url` with the same key, and only a query of a namespace
still serving it embeds there (`query_vectors`). The namespace's chunks queued under the old
model wait until its flip deletes them, so the old endpoint takes no backfill. Every boot
under the Postgres authority, with or without content namespaces, refuses the setting
without its URL, with a URL that is not an HTTP(S) API root without credentials, query or
fragment, as a prefix label, or naming the content model. Once no namespace serves the old
model, the setting can go, and only then can the model change again, since only one previous
model is kept:

```sql
SELECT count(*) FROM loom.content_namespaces WHERE models[1] = '<the previous model>';
```

A namespace serving any other model, such as the old prefix after a change of
`embedding_model` (a full re-embed of memories as well), is one the process cannot embed
with. The boot logs it and switches it as it does any other namespace, and the process
treats its model as an endpoint that is down: until its switch flips, its searches get no
documents vector and lose only their vector leg, and its chunks queued under the old model
wait until the flip deletes them. Memories and the other namespaces are not affected.

The directory row says where each namespace is
([content directory](content-directory.md#the-tables)), and a step acts on the row alone,
never on its process's setting, which reaches the replicas one restart at a time:

- `models` names the serving model first, which searches embed with, and while the
  namespace switches the model it switches to.
- `retired` names the models whose space on the namespace's shards is being deleted: no
  search reads them and no write is queued under them. A model the row both switches to
  and retires is built once its old space is gone.

A boot decides, under one Postgres advisory lock that every write of a switch takes:

1. Each switching row, one naming two models or retiring one, is pointed at the configured
   model: the model it switched to is retired, and it switches to the configured model, or
   serves it alone when it serves that model already. A switching row keeps its switch.
2. Active rows that are not switching and serve another model start switching to it, in
   name order, while at most `content_model_switches` rows switch.

So every switching row then serves or switches to the configured model, and a step that
frees a switch starts the next one toward the model its row now serves.

A placement and a boot read their own process's setting, so a change of it is done only once
a boot follows the last replica still on the old one. While the change rolls out, a replica
on the old setting places a new namespace under the old model; unless the end of a running
switch starts that namespace's switch, it waits for the next boot, and meanwhile its
searches keep their vector leg on each replica that embeds the old model. A replica on the
old setting that boots before the rollout ends points every switching row back at the old
model, retiring the space built so far, and the next boot on the new setting points them
forward again. After a rollout, restarting one replica starts any switch the old replicas
left behind.

A step (`advance`) takes the next of these, and is safe to repeat; two steps at once may
each queue a chunk at their own time while the process cannot embed the serving model, and
the drain may then embed it twice. Each pass of the embedding drain steps every switching
row of the cell, one at a time under the `content-model-switch` lease, skipping the orgs the
cell takes no work from (`step_all`), so a namespace with no writes still takes its steps. A
step runs its statements on each shard's writer service ([warehouse
services](content-directory.md#warehouse-services)), since it writes what its reads decide:

1. A row that retires models: once a read of the row confirms it still retires them, the
   step deletes each one's `vectors` (a patch part, with `lightweight_delete_mode =
'lightweight_update_force'`), queued chunks, centres and codes on each of the
   namespace's shards, one lightweight delete a table on `(org_id, ns_id, model)`, the
   queue's with the namespace's parked rows, and takes that model's count in `metering` back
   to 0. It then clears `retired` by a compare-and-set on the row it read, and a row left
   serving one model starts the next switch in the same transaction. `vectors`' key leads
   with the content version, so its delete reads every part of the namespace's partition.
2. A row building a model: the writer queues each chunk it writes under both models, so a
   chunk queued under the new model alone is one a step queued or one whose serving vector
   landed first, and the new space lacks it. While a shard has one (a read of the
   namespace's `embed_queue` rows in key order, which stops at the first), the step reads no
   more. Otherwise it reads the shard exactly: the live chunks with a serving vector and no
   new one, less those whose row under the new model the drain parked when that model
   refused them as too long ([the embedding drain](#the-embedding-drain)), which the new
   space never holds, and each live chunk without a new vector, queueing under the new model
   those with no row under it, queued or parked, that have a serving vector or are queued
   for one: beside its queue row under the serving model, at that row's time, so the drain
   reads them together, or at the step's time while the process cannot embed the serving
   model, whose rows the drain never takes ([backpressure](#backpressure)), else at their
   version's own time, so they drain behind the namespace's new writes. A chunk outside its
   org's embedding cap has neither and is never queued. The same statement reads both
   models' counts of chunks without a vector in `metering`
   ([unembedded chunks](#unembedded-chunks)), and the step writes the deltas that move them
   to what it found. The counts are approximate, and no step decides on one: the statement
   does not read its tables at one instant, and a drain's vectors and its delta are two
   inserts, so a drain that lands during the read leaves a count off by the chunks it
   embeds, and two steps that read at once write the same delta twice. The next exact read
   narrows the drift.
3. Once no live chunk has a serving vector and no new one, a refused one aside, so the new
   space holds every chunk the serving one does that it can, one compare-and-set names the
   new model alone and retires the old one, and the step deletes it as in 1. Only the step
   whose compare-and-set wins writes its read's delta of the new model's count, which no
   later step reads exactly; the old model's count goes with its space. A chunk written
   meanwhile is queued under both, so it holds the flip back only from its serving vector's
   landing to its new one's, and writes between steps do not keep a switch open.

The deletes run under the `knowledge.model_switch` path of the governance journal, a
housekeeping path: no search embeds with the space they remove. A namespace that is not
`active` waits.

## Erasure

Three steps of the erasure saga reach content shards, under the Postgres authority alone
(`server/knowledge/app/content_erasure.py`, run from `server/erasure/app/saga_steps.py` and
`server/erasure/app/label_reach.py`): a step finds a namespace's shard only through its
directory row, and ClickHouse-only and Loom Lite run none. A session erasure has no step
here, as documents have none in the cell.

`content_shards.erase_by_user`, a user erasure's step after `pg_knowledge.delete`, reads on
each shard, `content_erasure_page_versions` at a time, the versions of the org's namespaces
whose newest head row is the user's, or names one of the user's spellings in
`published_by`, `protected_by` or `hidden_visible_by`, each compared as a principal,
without its `human:`, `human:user:` or `process:` kind and lower-cased, as
`document_people.scrub` compares it (`server/knowledge/store/shard_erasure.py`). Each
namespace's writer then runs, ahead of its queued batches:

- for each of the user's versions, an `erased` head. From its commit the head check refuses
  every row of the version. It keeps the version's keys, address, revision and content
  hashes as deletion evidence, so a write of the erased revision or hash is refused
  `DocumentErased`, and nothing else of the row: no wrapped key, sealed metadata, title,
  tag, link, identity or person, and group 0 for its access group
  (`content_batch.ERASED_COLUMNS`). An erasure of a version older than the document's head
  leaves the head in place, and one of a `withdrawn` version, which was never acknowledged,
  keeps it `withdrawn` with the same columns stripped, so it never heads the document.
- for each other writer's version that names the user, a `withdrawn` one included, a head
  row of the same version, in the same state, with each such column `<erased>` (a scrub),
  as `document_people.scrub` rewrites a document's people in the cell.

A version whose newest head is `erased` or scrubbed is not read again, so a run that
completes leaves none to find. A writer's refusal fails the step, which runs again, and so
does a namespace of the org being restored when the step starts, or when a page that read it
is about to write (`namespace_restoring`). That refusal does not count the erasure's
attempt: a restore ends, or waits for an operator, so it never abandons the erasure. A page
whose writers a move holds, from its step 4 to its flip, fails the step the same way without
counting its attempt (`move_holds_writers`): a split holds them for its range's `term_df`
recount, up to an hour. The earlier head rows that still name the user, among them the
batch's row below a user's `withdrawn` version that the erasure stripped, and an erased
version's segments, vectors and code rows, stay on the shard, refused by the head check,
until the masking pass deletes them ([the masking pass](#the-masking-pass)).

`label_reached.erase`, the step that erases what an erasure of a label namespace reaches
([labels](labels.md#erasure)), runs on each reached namespace that has a directory row,
right after its cell documents (`content_erasure.end_label_reached_on_shards`). It reads on
each shard, `content_label_reach_page_documents` documents at a time in key order, the
documents with a version whose newest head row holds a reached label set or removal entry
that the erasure's plan admits. A version whose newest head is `erased` is not read again,
nor is a `withdrawn` one whose newest row an erasure stripped. A document whose latest
version the plan takes has every version ended, and one whose latest version stays has the
taken versions alone ended. The latest version is the newest that is neither `withdrawn` nor
`taken_back`, as in the cell: a `withdrawn` version never heads its document, and a move's
take-back deletes its copy's row of `loom.documents`. A reached copy ends whether or not its
document has every version ended, since its rows stay on the shard. Each ended version gets
an `erased` head, which the namespace's writers write as for a user's version,
`content_erasure_page_versions` a batch; a `withdrawn` one stays `withdrawn` with the same
columns stripped. A document an active hold names is skipped, with a `hold_waits` row per
hold of the scope `label_reached` naming those versions. A page fails the step as it fails
the user step. After the step it counts the reached versions its plan leaves into the
erasure's outside count, less those a held document's waits name, and the residue census
counts as `label_reached:content.heads` the versions the step would end now, one stored
after its read among them, which fails the saga's try and runs the step again. Document
drafts stay in the cell. The originals the ended versions name stay in `document_blobs`, as
those of a user's versions do: the masking pass leaves originals to the namespace's drop
([the masking pass](#the-masking-pass)).

`content_shards.drop`, a namespace erasure's step after `pg_knowledge.delete`, runs for
each namespace of the scope that has a directory row, its shadow and mirrors among them:

1. It takes every writer lease of the namespace, handed over by a live holder or taken once
   it expired ([a change of bucket count](content-writers.md#a-change-of-bucket-count) takes
   them the same way); a write meanwhile answers `writer_starting`.
2. Under the directory row claim of the namespace whose holds keep it (a shadow's target, a
   mirror's namespace, or itself), the claim a hold placement there writes under, one
   Postgres transaction reads those active holds and sets the namespace's `key_step`
   ([content directory](content-directory.md#reads)).
3. Each shard's `placement` row of the namespace turns `dropping` one generation above the
   `active` one, read back: no head of the old id lands from here, and no read serves it.
4. Under the claim again, one Postgres transaction reads the holds again, gives the name a
   fresh `ns_id`, `active`, with released lease rows and `key_step` cleared (`renumber`),
   ends a flipped or claimed move of the old id `dropped` ([moving a
   namespace](#moving-a-namespace)), for the scope's last namespace records the step in the
   erasure's ledger row, deletes the namespace's [permission
   feed](document-sources.md#permission-feeds) rows, and deletes its source keys, last. The
   fresh id's `active` `placement` rows go in after it; a write that comes first is refused
   by the head-insert guard and retried. The namespace is writable and empty at once.

The old id's rows, sealed and unsealed, stay under its `dropping` row until the masking pass
drops them ([the masking pass](#the-masking-pass)), and so do its lease rows. A namespace
being moved or restored fails the step, which runs again; a restore's refusal does not count
the erasure's attempt. The step marks itself in the ledger row in the transaction that
deletes the last namespace's keys, or alone when no namespace of the scope is on a shard, so
a Postgres restore that keeps the mark keeps every namespace's drop, and its replay runs the
step again only for an erasure whose mark the restore lost.

Under an active hold the namespace step keeps the namespace's `ns_id` in place of steps 3
and 4: its directory row turns `dropping`, so reads leave it out and writes answer
`ERASURE_RUNNING`; the step re-wraps under the holds' keys what they keep, deletes the
namespace's permission feed rows and its source keys, writes an `erased` head for each
version no hold keeps, marks the namespace for the recount and turns the row `active` again.
It writes no wait: once no hold keeps a version whose key it deleted, the hold rule the
release runs ends it. The user step skips each document an active hold names, with a
`hold_waits` row per hold naming the erasure's scope, `user_id`. The release leg runs each
wait once no hold names its document, by the scope the row names: the user step for a
user's, and for a namespace's, a list's or a label reach's, whose waits [the cutover
copy](#the-cutover-copy) carries from the cell or the label reach step writes, an `erased`
head on each version the row names, `content_erasure_page_versions` a batch; a version
written after those stays ([holds on content
shards](legal-holds.md#holds-on-content-shards)). Holds that cannot be read hold everything:
the step fails with `HOLDS_UNREADABLE` before it rewrites a head or deletes a key, and the
saga runs it again without counting the attempt. A namespace step that fails after it set
`key_step` clears it in a transaction of its own under the same claim, and so does a first
hold read that cannot read the holds, so a hold can be placed while the step waits or after
the saga stops retrying; but not once step 3 turned the shards' rows `dropping`: from there
no read serves the namespace, and only the unheld step can finish it.

## The masking pass

The masking pass (`server/erasure/app/content_masking.py`, the `content_masking` worker)
runs under the Postgres authority alone, every `content_masking_interval_seconds` (an hour
by default) and at start, on each shard's writer service, within
`content_masking_pass_seconds`. A run of a shard reads every namespace's `placement` row. An
`active` namespace whose directory row names it is masked from its `masking` watermark in
`pass_marks`; a `dropping` one that no directory row names any more, the old id a namespace
erasure renumbered, is dropped whole, and so, on a pooled shard, is a `dropping` one of an
org being deleted ([deleting an org](#deleting-an-org)). The pass reads no legal holds: a
hold never keeps an erased or withdrawn version, and a superseded or deleted version keeps
its segments ([holds on content shards](legal-holds.md#holds-on-content-shards)).

A run stages its keys in one `INSERT … SELECT` into `pass_sets` under a run number drawn at
random, then reads them back by kind under sequential consistency:

- each version with a head row inserted after its namespace's watermark and up to
  `knowledge_content_recount_settle_s` before the shard's clock, by its newest head, read
  under the decision settings: a row of its state unless it is `live`, and for an erased or
  `withdrawn` version, or one whose newest head names `<erased>` in a person column (a
  scrub), a `head` row for each head row below its newest. A withdrawn version never heads
  its document, and an erasure of one leaves the batch's row, which names the user, below
  its own;
- each version that has segments but no head row, whose `content_version` falls in its
  namespace's window less the orphan lag, twice `content_writer_lease_ttl_seconds` plus the
  send bound: a batch that never reached its head insert, for which no head insert can still
  land, staged `withdrawn`, as its next holder's closing record would end it;
- each version that a restore's marker inserted in its namespace's window less the orphan
  lag names and whose newest head is still `deleted`: a restore that did not land and no
  longer can, staged `deleted` (below);
- each dropped namespace, as one `dropping` row.

Each table then gets one lightweight delete, with `allow_nondeterministic_mutations`, that
reads the run's rows of the states it takes (`census.CONTENT_MASKS`) by its key's leading
columns (on `vector_codes_org`, by the set index on `content_version`), and every row of a
dropped namespace's `(org_id, ns_id)`:

| Table                                                        | The versions whose rows go                                                 |
| ------------------------------------------------------------ | -------------------------------------------------------------------------- |
| `heads`                                                      | the head rows below the newest of an erased, scrubbed or withdrawn version |
| `segments`, `held_keys`, the per-document tables of the cell | erased and withdrawn                                                       |
| `vectors`, `vector_codes_org`                                | superseded, erased and withdrawn                                           |
| `vector_codes`, `chunk_terms`, `embed_queue`                 | superseded, deleted, erased and withdrawn                                  |
| `postings`, `pair_postings`                                  | none: [the daily step](#the-daily-step) deletes them                       |

A superseded version keeps its head rows and segments for history reads, and a deleted one
its vectors, org list rows and per-document rows, which `knowledge.restore` brings back with
the code rows, chunk terms and postings it writes again ([org lists](#org-lists)). A delete
that takes deleted versions leaves each one whose newest head is `live` when it reads it, or
that a restore's marker names at its newest head while that restore's head can still land. A
writer's restore of a deleted version inserts that marker, a `pass_sets` row in partition 0,
which no run number takes, before the version's rows, and its head after them ([the
batch](content-writers.md#the-batch)). A delete takes only rows inserted before it reads its
subquery, so one that could take a restore's rows finds its marker or its head. A delete
counts only the markers inserted after its run's window end less the orphan lag, by when an
older marker's restore has landed its head or never will. A restore that did not land leaves
the version `deleted` at the head its marker names, since its close writes no head for a
version that has one; the run whose window less the orphan lag holds the marker stages the
version, and its deletes take the restore's rows and the version's own rows that an earlier
run left for the marker. A marker stays until its namespace's drop, so that run finds it
after a legal hold of any length, and a delete reads only its run's namespaces' markers.
Every other table loses rows only with a dropped namespace: term counts, centres, access
groups and bitmaps hold no document, an original's rows are shared by every upload of its
bytes, and a head row names no sync entry. The deletes on `heads`, `vectors` and
`chunk_terms` run with `lightweight_delete_mode = 'lightweight_update_force'` and write a
patch part ([partitions and parts](#partitions-and-parts)).

Before the deletes, the members they name are taken out of the org lists' sums, while their
vectors can still be read ([org lists](#org-lists)). Once every delete has returned, each
dropped namespace's restore markers, its batch logs, term statistics and org lists' records
on the shard (on the cell's service, [the batch log](content-writers.md#the-batch-log),
[term statistics](#term-statistics)) and the old id's lease rows are deleted, its
`placement` row turns `dropped` one generation up with its names cleared, and the rows below
it are deleted, so a count without `FINAL` finds the `dropped` row alone. The org lists'
sums then lose the members of models namespaces no longer serve and gain those of namespaces
re-listed on the shard, in a run with nothing to stage too. Then a run that staged a
superseded, deleted, erased or withdrawn version hands its keys to the daily step, and any
other run's partition is dropped (`DROP PARTITION`, not a mutation); only then do the
watermarks advance, to the window's end. A run cut short advances nothing: the next one
stages the same versions again, and an abandoned run's rows leave with the table's 30-day
TTL. A `dropped` row whose older rows a cut run left is found at the next run's start.

The window ends the settle time before the shard's clock, and the daily step deletes only
postings a run staged, so an ended version's postings stay at least that long, which the
recount's check needs ([the daily recount](#the-daily-recount)). While a slice's `training`
mark is live (`vector_training.live_training`) the namespace's watermark stays. A training
records the masking watermark when its mark is written; the first run after the mark clears
starts from it when it is the earlier, and keeps the training's nonce on its own row, so no
later run goes back again. A version that ended during the re-list so loses the code row the
re-list wrote for it.

The deletes run under the housekeeping paths `content.masking` and, for the batch logs, term
statistics and org lists' records, `content.namespace_drop` of the governance journal: the
head check already refuses every row they remove, and the erasure, head or drop that ended
them was recorded.

### The daily step

A run sends `postings` and `pair_postings` no delete for an ended version. An hour's ended
versions on a full shard touch every part of both tables, so an hourly delete would rewrite
them whole each hour, and it serves no reader: the page's head check refuses every posting
of an ended version ([the lexical leg](#the-lexical-leg)), `term_df` moves by the writers'
signed deltas and the recount joins live heads ([the daily recount](#the-daily-recount)),
and the bytes stay until the compaction's rewrite either way. Once its other deletes have
returned, a run that staged a superseded, deleted, erased or withdrawn version keeps its
partition of `pass_sets` and inserts one `handed` row there, of org and namespace 0. A run
cut before then leaves its partition to the TTL, and the next run stages the same versions
again. The keys are handed over rather than staged again from heads, since a run finds a
batch that never reached its head insert only by its segments, which its own delete on
`segments` takes.

The daily step (`content_masking.mask_postings`) reads the handed runs, each with its keys
of the ended states (`census.CONTENT_DAILY_MASKS`), and deletes those keys from each posting
table a page at a time, one lightweight delete a table a page, matched on their first 8
bytes, `doc_key8`. A page holds at most a million keys, a set of about 160 MiB, and run
numbers that fit one form field: runs go side by side while their keys fit, and a run of
more keys, such as a restage's, goes a key range at a time in key order, each range's last
key recorded in the run's partition (a `paged` row) once both its deletes have returned.
Two reads find a range's last key. The first reads the run's keys past the range's start
in the table's order, which stops a page on, at the namespace of the key after the page.
The second reads the keys before that namespace, fewer than a page, and each state's first
page of keys in it apart: a namespace's keys lie state by state, and sorting them all by
key would read the whole namespace at every range. Each read stops within a few granules
of its page, in blocks of one granule with no read-ahead, wherever the range starts.
Each delete leaves a deleted version a restore made live again or can still make live, as a
run's deletes do, counting the restore markers inserted after the settle time and the orphan
lag before the shard's clock. Once both deletes of a page of whole runs have returned the
step drops those runs' partitions, each `handed` row with its partition; a run paged by key
range drops its partition once both deletes of its last range have. Once every page has, the
step writes the shard's `postings` mark in `pass_marks` (org and namespace 0). A failed
delete leaves its page and those after it: the next step starts at that page, past the last
range a run recorded, and sends no page before it again. A handed run's keys stay for the
table's 30-day TTL, and the runs handed just after a step wait for the next, due one
`content_compaction_interval_hours` later. A step that fails runs again at the compaction
worker's next look, or the masking pass's next run with reclaim off, until one goes through,
but a failed shard the worker's cursor has no room to name waits for the next pass. So the
setting takes at most 336 hours: two intervals and two days fit in the TTL, and a shard
whose step one pass missed loses no key.

A shard's keys have waited for a step since its `postings` mark, or, before its first step,
since its oldest handed run. Once they have waited a day past the interval the [compaction
bound](#the-compaction-bound) no longer holds for them: the `content_daily_step` line of
`loom doctor`, which reads each serving shard, fails the shard, and a compaction or masking
pass whose step fails on it names it in the `late` shards of its worker status; its status
row names the step's error. No key leaves before the TTL, 30 days after its run was handed
over. Once the keys have waited the TTL less the interval and two days, and at least a day
past the interval, 27 days at the default interval and 15 at 336 hours, and as long since
the shard's last restage began, the step first stages every ended version of each `active`
or `draining` namespace on the shard again from its heads, whenever they were written, one
namespace at a time in one run it hands over to itself, and writes the shard's `restaged`
mark at when the restage began; then it deletes as it always does, the restage's run a key
range at a time. A step that comes an interval after the last does not restage. A version
whose handed run the TTL took is so found again by its newest head. A shard whose step is
tried only once an interval still restages two days before the TTL can take a key, and a
step restages again each time as long passes with no step gone through, so the TTL never
takes a restage's run before a later restage stages its versions again. A restage records in
its run's partition when it began and each namespace once staged (`restaging` rows), so one
cut short, by the pass's time or a failure, keeps its run, and the next step stages only the
namespaces it has not recorded. One that began longer ago than the margin is not gone on
with, since the TTL could take its first keys before the next restage: the step drops its
run, which no step reads, and begins another in a new run. The step stages them itself
rather than setting the namespaces' masking watermarks back, which an hourly run in flight
would write over. An erased version keeps its erased head until a step has deleted its
postings and pairs: the compaction pass deletes an erased head only in a run whose daily
step went through, and below the masking watermark its namespace had as that step began
(step 2 of [the compaction pass](#the-compaction-pass)). A version with no head row left is
not found again: a batch that never reached its head insert, whose segments its run deleted,
and an `imported` version [the retired-version purge](#the-retired-version-purge) took. Once
the TTL takes the run that handed such a version over, its postings and pairs stay, refused
by the head check, until its namespace is dropped.

The compaction pass runs the step first on each shard, so the same run's rewrite takes what
it deleted once the shard's bound is due ([the compaction pass](#the-compaction-pass)). It
waits for no writer replica: its bound is an erasure's, as the hourly deletes' is. A step
that fails leaves the shard's run to go on, since no other step's bound waits on a posting
delete, and fails the shard after its last step, so the worker's next look runs the shard
again. A look that runs a failed shard again runs the step only if none went through on the
shard since the pass started, and step 6 only if no rewrite went through since then, so a
step that keeps failing does not rewrite the shard at each look. With
`erasure_reclaim_enabled` off no compaction pass runs, and the masking pass runs the step on
a shard after the shard's run, whether or not that run went through, once its `postings`
mark is `content_compaction_interval_hours` old, and never while reclaim is on. A version's
postings and pairs so go within one compaction interval of the run that staged it, unless
the step fails, and leave storage at that compaction run's rewrite, within the shard's
bound; those a step deleted at a look after the pass's rewrite leave at the shard's next
rewrite. A dropped namespace's postings and pairs go in the hourly run with its other rows:
an org deletion on a pooled shard and a move's source drop wait for the `dropped` row the
run writes. With reclaim off the masking pass also deletes, just before the step, the
shard's finished hold waits (step 5 of [the compaction pass](#the-compaction-pass)), so a
finished wait's user id goes whether or not reclaim is on.

A restore of a deleted version writes its postings and pairs again, as it writes its chunk
terms. One that lands before the daily step has deleted the version's own leaves them beside
the new ones, since the step leaves a version whose newest head is live: the lexical leg
scores the version's postings twice and the recount counts its chunks twice, until the
version ends again and a later step deletes both copies.

## The compaction pass

The compaction pass (`server/erasure/app/content_compaction.py`, the `content_compaction`
worker) runs under the Postgres authority alone, with `erasure_reclaim_enabled`, once a
`content_compaction_interval_hours` (24 by default; `erasure_compaction_interval_hours`
keeps governing the cell's tables): the worker looks every 10 minutes and keeps the last
pass's start in its cursor, with the shards whose run failed, each with the compaction
bound the pass took for it, which each look runs again with that bound, its daily step and
its rewrite only if none went through since the pass started, and those whose rewrite waits
for a writer replica, whose rewrite each look runs again alone, until it goes through ([with
a writer replica down](#with-a-writer-replica-down)). A pass runs within
`content_compaction_pass_seconds`, and takes the shards in id order from the first past the
last shard the pass before it finished, whose run returned whether or not it failed, round
to that one; the cursor keeps that shard. A pass cut short leaves the rest of the cursor as
it was, so the next look starts another pass from past the last shard this one finished:
passes cut short each time still reach every shard in turn, within as many passes as it
takes to get through them all. A run of a shard first runs the masking pass's [daily
step](#the-daily-step), then works on the namespaces the masking pass does:

1. Each slice with a version erased after its `compaction` watermark and up to the earliest
   head time a masking run can still stage from (its `masking` watermark, or a training's
   earlier one that no run has started from, above which the training's re-list may have
   written code rows again), below which the masking pass has deleted the version's code
   rows for good, gets the centres of every complete generation recomputed
   (`vector_training.recompute_slice`, [training](#training)). A slice whose training is
   live keeps its watermark and is recomputed at the first run after its mark clears.
2. The erased heads inserted after the namespace's `evidence` watermark, more than
   `pg_erasure_evidence_hours` before the shard's clock, and up to its `compaction`
   watermark, which step 1 keeps at or below where a masking run starts, are staged in
   `pass_sets` and deleted by one delete on `heads`. Step 1 and the masking pass find an
   erased version only through its erased head, and both have read every one below that
   bound. A version whose erased head is its only head row loses it; one that still has
   earlier head rows, read under the decision settings, loses those and keeps its erased
   head for the next run, so an erased head never leaves while a row that holds the
   version's key could become its head again. The watermark then advances to the window's
   end, or to just below the earliest erased head left. Step 2 runs only in a run whose daily
   step went through, and up to the namespace's masking watermark as that step began: every
   masking run that staged a head below it handed its keys over before writing it, so the
   step has deleted those versions' postings and pairs, and until a step has, a late step
   stages an erased version again by its erased head ([the daily step](#the-daily-step)).
3. The access groups that no head row referenced at this run and at the namespace's newest
   record at least a day old ([access groups](#access-groups)) are deleted with their
   members under the writer leases of the namespace's buckets on the shard, each handed over
   by its live holder or taken once it expired, and each bitmap that holds one of their
   indexes is rebuilt ([bitmaps](#bitmaps)) before the leases go back. The groups no head
   row references now are recorded under a run of their own, up to
   `content_compaction_group_page` a namespace, and the records the run read are dropped.
4. The rows of each org list whose members were all erased, which no search probes, move to
   their nearest remaining lists ([org lists](#org-lists)).
5. Each erasure's `hold_waits` rows whose done row is older than 90 days are deleted by key,
   `content_hold_release_page` keys a read, every row of the wait written before then
   ([holds on content shards](legal-holds.md#holds-on-content-shards)). With reclaim off the
   masking pass runs this step with its [daily step](#the-daily-step).
6. Once the shard's [compaction bound](#the-compaction-bound) is due since its last rewrite,
   each table with masked parts takes `ALTER TABLE … APPLY DELETED MASK`, but `segments`,
   `document_blobs` and `held_keys`, whose masked rows are sealed and leave with merges. A
   part a patch part masks has no mask of its own, so on `heads`, `vectors` and
   `chunk_terms` the pass sends
   `ALTER TABLE … DELETE WHERE _row_exists = 0 AND _part IN (…)` over the parts written
   before a patch part of their partition, those whose data version is below the patch's
   block, `content_compaction_part_batch` parts a statement: it applies the patches and
   drops the masked rows in one rewrite, and a rewrite of a whole table would run at the
   merge pool's pace. It rewrites every mask alike: an erasure's, a supersession's, the
   daily step's and the [retired-version purge](#the-retired-version-purge)'s. Where the
   content directory records more than one replica for the warehouse's writer service,
   before each statement the step reads how many of them answer, through
   `clusterAllReplicas` over `system.one` on `ch_cluster` with
   `skip_unavailable_shards = 1`: fewer, or a read that fails, is a replica down ([with a
   writer replica down](#with-a-writer-replica-down)).
7. Once `content_space_pass_days` have passed since the last, [the space
   pass](#the-space-pass), which waits for a writer replica down as step 6 does.
8. The forced merge of `vector_codes` ([the vector leg](#the-vector-leg)).

Each rewrite is waited for (`mutations_sync = 2`) before the next statement. A run cut short
leaves its watermarks, and the next one repeats what it had not finished. The delete on
`heads` and the patched rewrites run under the housekeeping path `content.compaction` of the
governance journal, and the deletes on `access_groups` and `access_members` under
`knowledge.group_deletion`.

A replica's filesystem cache can keep a replaced part's segments until it evicts them, and
the pass clears no cache key, so under the Postgres authority an erasure whose scope reaches
an org's content shards, a user's or a namespace's, gets no `storage_clear_at` on its
receipt (`server/erasure/app/storage_clear.py`). Nor does any compaction rewrite the sealed
rows whose key an erasure deleted: they are unreadable from the key's deletion, and may stay
in active parts until a merge or the space pass.

### The compaction bound

A shard's masked rows are rewritten out of its parts within its compaction bound
(`server/erasure/domain/compaction_bound.py`). An org's bound is the larger of
`content_compaction_interval_hours` and its size in PB of source divided by
`content_compaction_pb_a_day` (12) days, at most 720 hours, so past 12 PB no org rewrites
more than 12 PB of source a day: 24 hours up to 12 PB, 100 hours at 50 PB, the ceiling from
about 360 PB. Its size is its stored bytes over every shard, each read at the shard's newest
hour the metering worker metered them ([metering](#metering)), over
`content_source_pb_bytes` (3,675 bytes a chunk at 4.1×10^10 chunks a PB). A shard takes the
shortest bound of the orgs with an active namespace on it, and the interval when its
metering read fails. A look that runs a failed shard again takes the bound the pass took
for it, which the worker's cursor keeps, and reads no stored bytes. Each run writes the
shard's `rewrite` mark in `pass_marks` (org and namespace 0) when step 6 returns, and step 6
runs once the bound less one interval has passed since, so no masked row waits past the
bound while the writer service's replicas answer. The bound never delays an erasure's
effect: the head check refuses an erased version's rows from the erasure's acknowledgement,
the masking pass deletes its postings and pairs within a compaction interval ([the daily
step](#the-daily-step)) and its other rows within the hour, and the rewrite takes every
plaintext row of it out of storage within the bound. A daily step that keeps failing leaves
the postings and pairs of the versions it has not deleted past the bound, and `loom doctor`
fails the shard from a day past the interval ([the daily step](#the-daily-step)).

### With a writer replica down

The content directory records the least replicas each warehouse's writer service keeps
(`writer_replicas`: 1 when the warehouse is registered, which waits for none, and `loom
content warehouse set` changes it), so each warehouse, a single-service one too, is judged
by its own count. While fewer of a warehouse's writer replicas answer than it records (with
two, one down), the ones left carry the hourly masking pass and the inserts, and step 6
waits: once a replica read finds fewer answering, the run starts no further statement on the
shard, and a statement already sent finishes. The shard keeps its `rewrite` mark and counts
as waiting, and the worker keeps it on its cursor with its bound's end, so each 10-minute
look runs step 6 alone on it, with no other step and no bound read, and the rewrite starts
within one look of the recorded count answering. The daily step and steps 1 to 5 and 8 ran
at the pass; the space pass (step 7) waits for the replicas too, with no deadline: too few
answering keeps the shard's `space` mark, and the next pass runs it.

The wait runs at most one interval past the bound: from the `rewrite` mark plus the bound
plus `content_compaction_interval_hours` on, step 6 runs on the replicas that answer, with
no replica read. At the defaults a shard of orgs under 12 PB has a bound of one interval,
and its rewrite is due at every pass, so a wait that ended at the bound would hold nothing
back; one interval covers an outage of about 5 hours at the load a cell is sized for.
Masked rows stay unreadable throughout.

The worker's cursor names at most 100 shards, the failed ones first, then the waiting ones
nearest their bound's end, and counts the others (`left`): the status row keeps 4,096
characters, and a longer cursor would be cut to text no look reads. A shard it has no room
for runs at the next pass over every shard, whole, and may wait up to one interval more. The
`content_compaction` line of `loom doctor` reads the cursor: it warns of each waiting shard
past its bound, with the hours past it and the command that records its warehouse's writer
replicas, and of the shards the cursor had no room for. It reads the registry only for a
shard past its bound, and skips one the registry no longer serves, which has nothing left to
rewrite. While the worker is off (`erasure_reclaim_enabled` false) no look moves the cursor,
so the line reads nothing and warns that no shard runs the pass: masked rows stay in their
parts until merges, and erased heads, unreferenced access groups and the centres of slices
with an erased version are kept. A waiting shard whose rewrite then fails keeps waiting. The
pass's worker status lists the waiting shards too (`deferred`), but the status row cuts that
field at 200 characters, so it names only the first few.

### The space pass

Step 7 rewrites the sealed table `segments` by partition (`ns_id % 64`), at most once a
`content_space_pass_days` (30) a shard, recorded by its `space` mark. It counts the masked
rows of each partition with masked parts, read with `apply_deleted_mask = 0`, and each
partition whose masked share passed `content_space_pass_masked_share` (20% by default, an
estimate) takes `ALTER TABLE segments APPLY DELETED MASK IN PARTITION ID`, waited for. The
rows it removes have no key left: it frees their space, and no erasure waits for it.

## The retired-version purge

The `content_retired_purge` worker (`server/erasure/app/content_retired_purge.py`) is
`knowledge_retired_purge` for content namespaces, under the Postgres authority alone, once a
day while `knowledge_retired_version_purge_seconds` is above 0, each pass within
`content_retired_purge_pass_seconds`. A run of a shard, on its writer service, reads the
legal holds of each `active` namespace the masking pass works on: a namespace an active hold
targets, or whose holds cannot be read, keeps every version that run, with its watermarks.
It then stages in `pass_sets`, in one insert under its run number, each version of an
`imported` document whose newest head is `superseded` past the retirement window, or
`deleted` past 90 days, so `knowledge.restore` keeps its 89, found by that head inserted
after the namespace's `retired_superseded` or `retired_deleted` watermark. One lightweight
delete per table reads the run's versions back: `segments`, `vectors` and the per-document
tables, then `heads` last, through which a run cut short finds the versions again; the
deletes on `heads` and `vectors` write patch parts. Once every delete has returned, the
run's partition is dropped and the watermarks advance. The deletes run under the
housekeeping path `content.retired_purge` of the governance journal, and the compaction pass
rewrites their masks within the bound, or up to one interval past it [with a writer replica
down](#with-a-writer-replica-down). Versions of other classes stay, as in the cell.

## Deleting an org

An org deletion (`server/erasure/app/org_delete.py`) reaches its content shards in two steps
of its own, on a cell alone (`server/erasure/app/org_delete_content.py`); ClickHouse-only
and Loom Lite have no content shard:

1. The content key step, before the job's Postgres batches: each namespace's unflipped move
   is aborted, and what an aborted move copied turns `dropping` on its target, as a
   namespace erasure does ([moving a namespace](#moving-a-namespace)); then its writer
   leases are taken, its `placement` row on each shard turns `dropping`, a flipped move's
   source copy included, read back, and its directory row turns `dropping`. That last write
   is refused for a row that changed since the step read it, and the next pass stops the
   namespace as it is then: a row that turned `moving`, whose move the next pass aborts, or
   one that a flip, a renumbering, a change of writer buckets or a restore changed, after
   which the marks may miss a shard or a bucket, or sit below its new generation. The step's
   own leases come with none of a take's wait ([leases](content-writers.md#leases)), which
   the org's stop wait ([deleting an org](cells.md#deleting-an-org)) has outlasted. The
   abort's leases come with it: a move run is not a writer the stop wait counts, and one
   that stopped unheard may still have a write to its target under way that it never
   announced, such as its flip's `placement` row. A namespace whose directory row reads
   `dropping` already leaves out the org's dedicated shards: the row keeps reads and writes
   off it, and step 2 drops those shards whole, or has dropped them. The namespaces go in
   name order, each org at this step in an even share of the pass's time, as at the job's
   other steps: one whose share runs out stops before the next namespace, keeps the last one
   it stopped on its record, and goes on after it at the next pass. So does one whose move's
   abort or drop would wait longer than the pass has left, and a later pass finishes it.
   That bound is the pass's time left, not the org's share: a share can be shorter than an
   abort's wait at every pass. An abort's wait is the longest its lease takes can run. They
   try for a lease TTL and a take's wait, long enough for a stopped run's rows to go stale
   and be waited out, and a run that stops as the tries end is taken then and waited for a
   take's wait more. A take of a row that a live run still holds when the tries end fails,
   which counts a round. The first namespace the step reaches in a pass, of whichever org,
   leads it: its abort or drop is not held back for its wait, since a later pass would reach
   that namespace no earlier. It is cut where the pass's time left runs out, which fails the
   step and counts a round. An abort longer than every pass, such as a take's wait at the
   longest TTL with a `ch_timeout_write_s` of several minutes, leaves the deletion stuck
   after its rounds, each logged with both settings, rather than the supervisor cancelling
   every pass inside the step with no round counted. The orgs go oldest deletion first, so
   an org deleted later never takes the lead from one deleted earlier. Then one Postgres
   transaction deletes the org's source keys, hold keys and held source keys, and records
   the org's content id and, the first time, the commit's time as the deletion's
   `unreadable_at`; the job's record takes them only once that transaction committed. From
   that commit no sealed byte of the org opens, in a shard, a batch log or a backup, held
   versions included: an org's deletion is outside a hold's scope. The org's wraps go with
   main's key batch, since they wrap its memory and journal keys too.
2. The content shard step, after the batches. On a pooled shard the masking pass drops the
   org's `dropping` namespaces whole, and the copies their moves left, and turns their
   `placement` rows `dropped`, ids only. The step waits until every `placement` row of the
   org reads `dropped` on each pooled shard the directory or one of the org's moves names,
   ended moves among them, which also covers a copy the directory no longer names, such as
   an aborted or reverted move's target; a pooled shard that never held a row of the org is
   not read. Before any database drops, the step reads what depends on the cell's
   configuration, so a cell that cannot read it waits with every database in place: the
   backup configuration of each ClickHouse Cloud service that may have held the org's rows,
   those of the pooled warehouses and the org's own (another org's dedicated warehouse never
   did), and each dedicated warehouse's caches. Each org at this step has an even share of
   the pass's time, as at the key step. Each service of a dedicated warehouse drops its
   filesystem cache on every replica of `LOOM_CH_CLUSTER` (`ON CLUSTER`), waiting for them
   at most the shorter of the time left in the org's share and three seconds less than the
   client's own cut for a DDL statement (`ch_timeout_ddl_s`, or with none the driver's read
   timeout), so the error names the replicas that did not finish. It then reads the cache
   back from each replica (`clusterAllReplicas`). A replica that does not finish the drop in
   that time fails the read, and the step waits rather than read one replica alone. A
   ClickHouse Cloud warehouse waits while `LOOM_CH_CLUSTER` is empty, since its endpoint
   balances over its replicas. Then each dedicated shard's namespaces get `dropped` rows,
   ids only and naming the cell, on the cell's first pooled shard, read back, so a Postgres
   restore's reconcile still finds the ids; then its database is dropped
   (`DROP DATABASE … SYNC`) under a query id of its own and with no time limit on the
   server. A limit would end only the statement: ClickHouse would go on removing the tables
   where no system table shows it, and a second drop returns at once, since the database has
   left the catalog. So while the drop still runs on a replica (`system.processes`), or a
   table it queued for removal is still listed (`system.dropped_tables`), as a table a
   reader holds stays once the drop ended, the step waits and sends no second drop. A
   removal that fails is queued again a few seconds ahead, while a migration's `DROP TABLE`
   queues its table due only after the server's delay, so the read counts a table from a
   minute before it is due. After a restart, a table the drop had not removed is queued due
   that delay after its metadata was last written, so it too counts only from a minute
   before then. The step reads again after a drop returns: the client's resend on a fresh
   connection can reach a replica that answers at once. This wait has no bound and warns
   with the drop's query id; the client still stops waiting at its DDL deadline. Then, where
   Loom backs the shard up rather than a ClickHouse Cloud service, its backups are deleted
   once no backup of it runs and no backup look holds the shard's lease. The caches are
   dropped again and must read back empty. At any call of this step
   (`org_delete_content._reaching`), a shard, a service or the lease store that cannot
   answer now is a wait: it does not answer, or answers with a state of its own that clears
   by itself (`ch_errors.store_wide`: Keeper lost, too many queries, a busy pool); a lease
   lost while the backups are deleted is one too. The next pass repeats the step: ids kept
   already are not written again, and the drop is `IF EXISTS`. Any other failure, at the
   connect or after it, fails the step and counts a round: a login or a grant a service
   refuses, a cluster name it does not define, a failed database drop when ClickHouse no
   longer drops the database, or any failure of the bucket the backups are in, which the
   step never waits for, a timeout or a connection it cannot open among them. The deletion
   records the dedicated warehouses, `dropped_at`, and `backups_expire_at`, by when every
   backup that held the org's rows has expired: the longest of two
   `content_backup_window_days` where Loom backs shards up and each of those Cloud services'
   backup period and retention together. Then `content_directory.forget_org` deletes the
   org's lease rows, `content_moves` rows, `content_namespaces` rows, dedicated
   `content_shards` rows, the warehouses left with no shard, and `content_orgs` last.

The org's batch logs on the cell's service go with the job's ClickHouse tables, by the
content id the deletion recorded. Both steps can run again, so a deletion stopped anywhere
resumes. The key step goes on after the namespace its record keeps; `loom org erase`, which
runs a deletion again, clears that and starts the step from the first namespace. The shard
step repeats from the start. A failure, step 1's leading abort cut at the pass's time left
among them, runs the deletion's next round; a wait (a step out of time in the pass, or one
of step 2's waits, among them a shard, a service or the lease store that cannot answer now
by `_reaching`'s rule) counts none, leaves the org for the next pass, is logged, and counts
in the `loom.org_delete.waiting_orgs` gauge. Once `backups_expire_at` has passed, the
`deleted_org_warehouses` line of `loom doctor` warns about each dropped dedicated warehouse
whose services still answer, probing the warehouses side by side: they hold no database, and
are the operator's to delete. A pooled shard's backups keep the org's plaintext rows until
they expire; its sealed rows there cannot be opened from step 1 on. The deletion's
[receipt](cells.md#deleting-an-org) answers `unreadable_at` and `backups_expire_at`.

## Backups

Each shard is backed up whole by its warehouse's services: every table of its database,
`postings`, `term_df`, the code rows and the holds among them, so a restored shard serves by
both legs and keeps its holds and its embedding queue. No cell table records a backup: the
listing of a shard's backups gives each one and its start, from which a [restore](#restore)
replays the batch logs.

A warehouse whose registry row names its ClickHouse Cloud service (`cloud_service`, [the
directory's tables](content-directory.md#the-tables)) is backed up by that service, on the
schedule its backup configuration holds. At start, and in the `content_backups` line of
`loom doctor`, Loom reads each such service's configuration from the ClickHouse Cloud API
(`content_cloud_api_url`, in the organization `content_cloud_organization`, with
`content_cloud_api_key`, a key allowed to view the service's backups). A service falls short
when it backs up less often than `content_backup_hours`, or keeps a backup less than its
period and `content_backup_window_days` together: its oldest backup is up to a period
younger than its retention, and one at or before the window's start must be kept. A
shortfall is a warning at start and fails the doctor's line, since a change in the Cloud
console must not stop every replica at its next restart. An API that does not answer is a
warning in both, and the services after the first are not asked. A Cloud warehouse with no
API key refuses the start.

Every other warehouse's shards are backed up by the `content_backups` worker
(`server/knowledge/app/content_backups.py`) to `content_backup_destination`, the prefix of
a bucket in the URL form ClickHouse's `S3()` takes. Every hour it looks at each shard under
the shard's lease (`content-backup:<shard>`):

1. It reads the backups the shard's writer service is taking under the destination and the
   shard's newest backup there (`system.backups`), then lists the shard's backups under
   `<prefix>/<cell>/<shard>/`, each a directory named by its start on that service's clock,
   `<start>Z-full` or `<start>Z-incr`. A backup is complete once its `.backup` file, which
   ClickHouse writes last, is there.
2. With no backup of the shard running and none complete within `content_backup_hours`, it
   sends `BACKUP DATABASE … TO S3(…) ASYNC`: a full backup when the newest full one is
   `content_backup_window_days` old or there is none, else an increment on the newest
   complete backup. The statement carries no time limit (`max_execution_time` 0), which
   ClickHouse would count over the whole backup. It starts none while
   `content_backup_concurrency` backups of other shards run on the service, so a
   warehouse's shards spread over the hours rather than all back up beside its inserts and
   merges at once. A backup that hangs holds back the later ones of its shard and the
   deletion, or the removal after a move to another cell, of an organization whose
   dedicated shard it is, and counts toward that limit, until an operator ends it on the
   replica that takes it (`KILL QUERY WHERE query_id = '<query_id>'`, the id from
   `system.backups` there).
3. It deletes the backups no restore in the window needs: one not running and not complete,
   and every one started before the newest full backup that is a window old, whose chain
   restores any time in the window. A chain is so kept up to two windows, 14 days by
   default. A deletion takes the `.backup` file first, so a backup whose deletion stops
   midway is never read as complete.
4. It reports a failed leg of the pass when the shard's newest backup on the service ended
   failed or cancelled, with the service's error, when the shard's newest complete backup
   started more than twice `content_backup_hours` ago, and when its due backup waits for the
   others on the service or starts once that newest complete one started
   `content_backup_hours` and two hours ago. The two hours cover the hour between looks and
   as long again for the passes, which their 15-minute deadline bounds. Every look checks a
   due backup, so none that waits or starts later goes unreported. A shard whose backups
   keep failing or waiting so fails every look, and the worker reads as degraded.

Each cell that holds a shard and backs it up itself keeps its own chain of it, under its own
number: a shard two cells hold costs two chains, and an org's move between cells deletes the
old cell's chains of the org's dedicated shards at removal
([moving an org](cells.md#content-shards)).

A shard a whole shard's [restore](#restore) replaced takes no backup and is not reported
overdue. Each look deletes its backups once the shard it was restored into has a complete
backup of its own, or is not one the worker backs up: replaced or being restored itself,
whose run needed such a backup, or backed up by its ClickHouse Cloud service. No restore
reads them, since a replaced shard is not restored again, and until then they and the batch
logs are the only copy of what that shard holds. So they hold its orgs' rows for a look past
that backup, not for good. `loom doctor` warns on its database while its service, answering,
still holds it, which the restore could not remove ([restore](#restore), step 4).

The destination is an object store, not a backup disk: no ClickHouse statement lists or
deletes a backup, so Loom lists and deletes through the S3 API, with boto3 (the `aws` extra)
and the credentials boto3 finds. The shard's service writes with the static keys its `<s3>`
configuration holds for the endpoint, or with its own credentials (environment, instance
role) where Loom's ClickHouse user has `s3_allow_server_credentials_in_user_queries`, which
is off by default; with neither it refuses every backup. Only AWS hosts of the form
`<bucket>.s3.<region>.amazonaws.com`, with no dot in the bucket's name, or
`s3.<region>.amazonaws.com/<bucket>` are taken: boto3 lists and deletes at the host named,
which the outbound host allowlist holds, us-east-1's included rather than the global host
boto3 sends to by default. The settings refuse any other AWS host, the region-less and
`s3-<region>` forms included, at which boto3 would reach another host or read the bucket
wrong. A self-managed shard's database is on one server (a `Replicated` one on more than one
host is refused, [the schema](#the-schema)), whose `system.backups` lists every backup of
the shard that is running. On a versioned bucket a deleted backup's objects stay as
noncurrent versions until the bucket's lifecycle rule expires them. A deployment with such a
warehouse and no destination, or no boto3 1.36 or later, refuses to start, and the worker
fails each pass while a warehouse registered later has none. The doctor's line also fails on
a shard with no complete backup started within twice `content_backup_hours`, one that has
none included. ClickHouse-only and Loom Lite read none of these settings.

A backup copies the tables one at a time while writes go on, so it has no single point in
time, and it copies no lightweight-update patch parts: the rows the [masking
pass](#the-masking-pass) deleted with one are in a backup until the [compaction
pass](#the-compaction-pass) rewrote their parts, so a restored shard needs masking again. An
erased document stays in the backups taken before its erasure until they are deleted: up to
two windows later on a warehouse Loom backs up, after the retention its configuration holds
on ClickHouse Cloud.

A restore replays the [batch logs](content-writers.md#the-batch-log) from an hour before its
backup started. The oldest backup the window needs started up to a window, a backup interval
and two hours ago, as a look reports a backup that waits or starts later (step 4), so with
the defaults the replay reads logs 8 days and 3 hours old. The batch logs are kept 9 days,
and the settings refuse a `content_backup_window_days` and `content_backup_hours` whose
window, interval and three hours do not fit in 9 days.

## The embedding drain

A write's chunks reach the vector leg through the shard's `embed_queue`: the writer queues
each chunk it inserts without a vector under each model its namespace queues under, and the
`content_embed_drain` worker sends them to the [content embedder](#the-content-embedder) and
returns their vectors to the writer (`server/knowledge/app/embed_drain.py`). It runs under
the Postgres authority alone; ClickHouse-only and Lite have no content shard.

A pass first steps the switching namespaces ([a change of model](#a-change-of-model)), then
gives every shard of the cell but those a [restore](#restore) replaced a turn, each an even
share of the time the pass has left, from a shard the process's holder name picks, so the
workers pods spread over them. A turn holds the shard's lease, `content-drain:<shard>`, so
one process drains a shard at a time, and runs batches until the queue is empty or its time
is spent; a shard another process holds is passed over. A process that loses its lease
stops, and a vector it returns late is dropped by the writer if its version's head moved.

A turn's round-robin runs over a window of the shard's orgs with queued chunks, from the org
after the one it served last, as many as `content_embed_drain_read_chunks` (10,000) holds a
batch of, leaving out the orgs the cell takes no work from and those past their daily
budget. `embed_queue`'s key is `(org_id, ins_time, ns_id, doc_key, content_version, chunk,
model)`, so each read of it (`server/knowledge/store/embed_queue.py`) is a range of the key
and costs the rows it returns, however long the queue is: the next org with a queued chunk
is the first row past the org before, and an org's chunks newest first are the key read
backwards from below the org's last pick. Each read takes an even share of the setting, at
least a batch, and an org whose read runs out while more of its chunks are queued is read
again before the round-robin goes on, so a read's size never bounds an org's share. An org
whose every queued chunk the turn picked, or that passed its budget, leaves the window, and
the next org with queued chunks takes its place. While the window holds fewer orgs than the
setting holds batches, each batch's pick looks over the shard's orgs again once the last
look went round, so the window holds orgs with work while the shard has them: an org that
queues chunks while another's backlog drains joins the window at the next batch. The look
costs a statement for each org with queued chunks, and one more for each org the turn
drained that still has rows queued, which is read from its newest row down to the newest the
turn found of it: a chunk it queued since is picked in the same turn, and a chunk the turn
picked, one that waits for its writer's batch say, is never picked twice. Once the window
has handed out `content_embed_drain_read_chunks` chunks, or emptied, the next one opens. The
reads leave out the models the process cannot embed with and the rows parked at queued time
zero (below). Every statement of the drain runs on the shard's writer service, sent as a
decision under sequential consistency.

The writer sets a queue row's `ins_time`, one time for each model's row of a chunk, so a
chunk's rows sit side by side and a retried or replayed insert names the same rows. A
requeued chunk takes the time of its row under the serving model, or the step's time when
the drain cannot take that row, else its version's own time, so a namespace's new writes
drain ahead of its backfill.

A batch takes up to `content_embed_drain_batch_chunks` (1,000) of the picked chunks and:

1. reads its versions' newest heads beside each chunk's segment and the next, in one
   statement, then, while a window reaches past what it read, as many segments again as it
   read (`segments.reach`), and no other segment. A version whose head is no longer `live`
   is opened for nothing, so no text of a version erased, superseded, deleted, withdrawn or
   taken back after it was queued is decrypted or sent: its queue rows are deleted and its
   counts taken back, as for a live version missing a segment a window reaches. A version
   with no head yet, whose writer's batch is still landing, waits for a later turn. A row
   under a model the namespace no longer embeds with, or under an id its name no longer
   holds ([erasure](#erasure) gives it a fresh one), as its row reads again from Postgres
   (the row a process cached may predate a switch or an erasure that just ran), is deleted
   before anything is read for it; a retired id's counts stay under it, where no search
   reads;
2. unwraps the live versions' document keys from one Postgres key statement for the batch
   (`source_keys.read_org_keys`), a deleted source key an active [legal
   hold](legal-holds.md#holds-on-content-shards) keeps included, and opens a version whose
   source key is gone through the `held_keys` row a document hold keeps of it; a version
   neither opens has ended;
3. rebuilds each chunk's embedding input from its window's segments, the text and context
   its write embedded ([segments](#segments)), so its input digest is the write's, and sends
   each chunk once to each provider call its models need, in a call of each org
   (`customer.groups`): the served embedder once for every prefix model, each cut from that
   one vector, and the endpoint once for its model. The cuts and their int8 codes are built
   off the event loop, on the drain's one thread, a batch at a time. Each call's tokens are
   metered and charged to its org's budget as the call returns. An input the embedder
   refuses as too long (`length_refusal`), found by sending that call's inputs again one at
   a time, is that chunk's alone: it keeps its count and stays lexical. Its row under the
   serving model is deleted; its row under the model a switch moves to is parked, inserted
   again at queued time zero and then deleted, so no read of the drain reaches it and the
   switch counts the chunk as done in the new space rather than queue it again ([a change of
   model](#a-change-of-model));
4. returns each namespace's vectors in one `content_writer.submit_vectors` call, so a
   chunk's vectors under both models of a switch land in one insert, except where an org's
   embedding route carries one of the two calls, whose vectors land on their own ([route
   lanes](embedding-routes.md#route-lanes)); the writer drops a vector whose version is no
   longer `live` or whose model a switch retired ([content
   writers](content-writers.md#embedding)). It then deletes that namespace's settled queue
   rows, landed or dropped, and takes back the count of each dropped vector, before the next
   namespace's call. The delete goes first, so a count is never taken back for a row a
   failed delete left queued.

Each delete of settled queue rows, in step 1 or step 4, meters the rows it deleted that were
the org's backlog ([backpressure](#backpressure)) as `embed_queue_settled`, per namespace,
in the minute it ran: the org's share of the drain, which backpressure reads from a given
minute. Those are the rows under the namespace's serving model or, while the process cannot
embed that model, the rows under the model it switches to that have a row under the serving
model at their time, which the drain counts before the delete. A namespace has at most a row
for each minute the drain settled any such row in, and a row leaves a day after its minute
(`016_settled_metering_ttl.sql`). Other rows, such as a switch's backfill, are not metered,
nor are the rows of a retired id, which no drain work settled.

An embedder that fails ends the pass once what it already sent has landed: the rest stays
queued, the queue grows while it is down and drains once it answers. A call held for its
org, by the org's switch for model calls, the gateway or an unread identity
(`customer.GROUP_HOLDS`), leaves that org's chunks queued, every model of them, and the
other orgs' calls go on. A writer that fails leaves its namespace's rows for a later batch.
A namespace's switch step that fails is noted on the pass and the others step, and the drain
runs whether the steps did or not. A model the process cannot embed with, one a boot logged
([a change of model](#a-change-of-model)), is left out of its reads until it restarts: its
chunks wait for a process that can or for the switch that retires it, and hold no other
chunk back.

### Fair shares and budgets

Each shard's drain shares itself among the orgs with queued chunks by deficit round-robin
over tokens (`server/knowledge/domain/embed_drain.py`): a round gives each org
`content_embed_drain_quantum_tokens` (8,192) times its weight, and an org takes its next
chunks, newest first, while the tokens they are estimated at fit its deficit. A chunk's
tokens are known only once its text is read, so a pick charges each the mean of its org's
chunks the process has counted on the shard (of every org's before the org's first, a whole
quantum before any), and the batch's count settles the difference. A visit's deficit never
passes the org's quantum times its weight plus one chunk's estimate, as in deficit
round-robin, so what an estimate overcharged, a whole quantum a chunk in a process's first
batch on a shard, comes back only up to that, and no org runs ahead on credit. A visit a
batch's limit cut short, or an org's read ran out of while more of its chunks are queued, is
resumed without a new quantum once its next read is in. The rounds in which no org would
reach a chunk's estimate are added in one step, so a pick takes as many steps however small
a weight is. Each turn starts every org's deficit from nothing, since another process may
have drained the shard since this one's last turn on it; the rotation and the counts carry
over. Over a run each org takes its weight's share of the tokens to within a quantum and
what a batch's estimate missed by, and one org's backfill takes only its share while others
have work.

An org's controls are a `content.embedding` row of `loom.runtime_overrides`, which
`/v1/admin/content_embedding.set` writes and every process adopts with the other overrides
(`server/core/embed_controls.py`, [cell
administration](../operations/cell-administration.md#set-one-orgs-content-embedding)):

- `weight`, its share against the other orgs on each shard, 1 by default, from 0.01 to
  1,000;
- `daily_tokens`, the tokens the drain may send for it in a UTC day, unset by default.
  Spent, its chunks wait for the next day, searched by their words alone. The drain reads
  the spend of an org with queued chunks from the day's `metering` rows of its namespaces on
  its shards, at most every `content_embed_budget_read_seconds`, and adds what its own calls
  sent since. Another process's calls count only from its next read, so each of the P
  processes draining the org's shards at once can send what was left at its read, and the
  org can pass its budget by up to P - 1 times that, plus a batch each; a shorter
  `content_embed_budget_read_seconds` narrows the window. An org whose spend cannot be read
  waits as if spent, alone;
- `window_days` and `sources`, its embedding cap: a writer queues the chunks of a document
  that changed upstream within the last `window_days` days and, with `sources`, of one of
  those sources (the zero id for direct writes and uploads). Every other chunk stays lexical
  and is never sent to the embedder. A wider cap applies to later writes; a direct write
  changed when it is written.

The drain meters the tokens it sends per namespace and provider model, as
`embedding_tokens:<model>`, in the shard's `metering` rows, the hour it sends them.

## Unembedded chunks

Each namespace's count of live chunks without a vector under each model is a signed delta in
`metering`, under `unembedded_chunks:<model>` and one fixed hour
(`content_metering.COUNT_HOUR`), so the shard sums a namespace's deltas into one row and a
read of the count is a read by key, however long it has counted. A writer's batch adds one
for each chunk it inserts without a vector, queued or outside its org's cap, and takes one
off for each vector it inserts; the drain takes one off for each queued chunk whose vector
the writer dropped or whose version ended before it was sent. A switch's exact read moves
both models' counts to what it found ([a change of model](#a-change-of-model)), and a
[restore](#restore) moves each model's count of every namespace it brings back to an exact
read; the counts are approximate otherwise, and a chunk outside the cap whose version ended
keeps its count until the daily recount corrects it
([the daily recount](#the-daily-recount)).

A search reads the serving model's count in its slices' plan statement, which the process
keeps with the slice's statistics (`vector_codes.slice_stats`), and names the namespaces
that count chunks in its `coverage`: the knowledge leg's `partial` entry, reason
`unembedded` ("some text searched by its words alone"), with those namespaces: a hybrid
search finds their unembedded chunks by their words alone, a vector-only search not at all.
The search reads no `embed_queue` row and adds nothing to its candidate statement.

## Metering

Each content shard's `metering` rows hold its namespaces' usage, per namespace and UTC
hour, as ids and numbers: a SummingMergeTree sums each `(org_id, ns_id, hour, metric)`.
ClickHouse-only and Loom Lite have no content shard and keep their own counts and measures.

| Measure                     | Kind          | Written by                                                              |
| --------------------------- | ------------- | ----------------------------------------------------------------------- |
| `documents`                 | running count | each writer batch, corrected by [the daily recount](#the-daily-recount) |
| `written_bytes`             | per hour      | each writer batch: the text bytes of its new versions                   |
| `stored_bytes`              | level         | the metering worker, once an hour: its bytes in every table             |
| `chunks`                    | level         | the metering worker, with `stored_bytes`: its `segments` rows           |
| `search_cpu_us`             | per hour      | the metering worker, from the search service's query log                |
| `unembedded_chunks:<model>` | running count | writer batches and the drain ([unembedded chunks](#unembedded-chunks))  |
| `embedding_tokens:<model>`  | per hour      | the drain ([fair shares and budgets](#fair-shares-and-budgets))         |
| `recall_*:<model>`          | per hour      | the recall check ([the recall check](#the-recall-check))                |

A running count is a signed delta under one fixed hour, as the count of
[unembedded chunks](#unembedded-chunks) is, so a read of it is a read by key. A writer batch
inserts its namespace's `documents` delta with its other rows, before its heads and under
the batch's deduplication token: +1 for a new document or a restore, -1 for a deletion, a
take-back or an erasure of a live version, 0 for a new version or a metadata change. A
batch retried past the table's deduplication window, or one whose outcome is unknown, marks
its namespace for the recount, which brings the count back to the namespace's live heads,
and a [restore](#restore) moves the count of each namespace it brings back to them too.

The `content_metering` worker runs under the Postgres authority every
`content_metering_interval_seconds` (`server/knowledge/app/content_metering.py`), on the
writer service of each shard no [restore](#restore) replaced. For each full hour of the
search service's query log once it is `content_metering_log_lag_seconds` old, it writes the
ClickHouse CPU of the selects that read the shard's database, the candidate statements'
vector legs included, to the org of their quota key, which carries `<org>:<subject>`. A
content statement's query tag names the namespaces it reads after the operation and the
request id (`ns=<id>,<id>`, `ch.namespaces_tag`); a statement over several is split over
them in proportion to their chunks on the shard (their `segments` rows), and one that names
none of the org's namespaces there, such as one run under the private-work rule, whose tag
is empty, is split so over every one of them. While the chunks cannot be read the split is
even. A writer's batch sends no quota key, nor do the read of an org's usage for its
[quotas](#quotas), a slice's training check and an org's lists check, so a shard whose
search service is its writer's meters none of the writer's statements as a caller's. A
first pass reads the last `content_metering_backfill_hours` hours of the log, and a pass at
most that many.

Then, once an hour, it reads every table of the shard that holds namespaces' rows (a
MergeTree table with `org_id` and `ns_id` columns), `vectors`, `vector_codes`,
`vector_centres` and `access_principal_groups` among them, and writes each namespace's bytes
on disk, summed over them, as the hour's level: each active part's `bytes_on_disk` times the
share of its rows that are the namespace's, as the usage reads apportion a part. Each table
read, including the chunks read for the search CPU split, runs at most
`content_metering_scan_seconds` (at most 600, below the 900 seconds a pass runs) and starts
only while the pass has that long left. An hour whose read fails is not metered and is tried
again the next hour. What a pass has no time left for stays due for the next pass, which
starts after the first shard the pass ran out of time on and reads only the tables of the
hour the process has not read yet: a shard whose reads take longer than a pass leaves the
others theirs and is metered over several passes, and its search hours wait rather than
split evenly. Either measure is metered whatever the other does.

With each hour's stored bytes the worker writes each namespace's chunks, its `segments`
rows, which the operator's status sums by org
([dedicated shards](content-directory.md#dedicated-shards)). Once they are in, it records
the shard's totals on its `loom.content_shards` row, which placement reads
([placement at creation](content-directory.md#placement-at-creation)): the bytes on disk of
every table's rows, those of namespaces it does not meter and its own included, the text
bytes the namespaces wrote in the hour before, and the CPU of the newest hour of the search
service's statements it metered, summed over the namespaces. A record that fails leaves the
last hour's totals until the next hour's.

Each hour's rows of a measure go out in one insert with the worker's own marker row of that
hour (`org_id` and `ns_id` 0, metric `metered:<measure>`), under a token of the shard,
measure and hour, so a pass reads which hours are metered and writes none twice, and a
runner past its workers lease writes nothing. A search sends no `metering` insert. A
namespace that is `dropping` or `dropped`, or whose org takes no work, is not metered.

## Quotas

A content namespace's writer checks its org's quotas in each batch, before any insert
(`server/knowledge/app/content_quotas.py`, [the batch](content-writers.md#the-batch)): the
documents limit of [org quotas](org-quotas.md) (the org's own, else
`org_default_max_documents`), `content_org_max_bytes` stored and
`content_org_max_written_bytes_per_hour` written in a UTC hour. An entry that would take the
org past one of them is refused and nothing of it is written: 409 `QUOTA_EXCEEDED` with the
unit it passes (`documents` or `stored_bytes`), or, as the hourly bytes free themselves when
the hour turns, 429 `RATE_LIMITED` with `reason` `written_bytes_per_hour` and a wait until
then. Either names the org's usage only where the answering process has read it, since the
refusing writer may be another process's. One that adds no document and no bytes (a
deletion, a metadata change, a new version past the documents limit alone) is admitted
whatever the org holds. An erasure step (an erasure or a scrub) is never refused and makes
no room for the other entries of its batch.

The check reads the org's usage as this process last read it, plus what its batches
committed since: its live documents, the running count of its content namespaces plus the
count `loom.org_usage_counts` keeps of its other namespaces; its stored bytes at each
shard's newest metered hour; and the bytes it wrote in the current UTC hour, from 0 once the
hour turns. A deletion makes room for every other entry of its batch, as the check counts
the entries that give a document back before the rest. A batch adds its `metering` rows'
change once its commit returns, an erasure's included. A read that landed while it committed
may count the batch or not, so the batch then adds only a fall in live documents and no
added documents or bytes, which errs toward admitting either way. A batch that raises adds
nothing, and the next read counts what of it landed. Content namespaces write no
`loom.org_usage_counts` row. A process reads an org's usage, one statement on each shard
that holds its namespaces, all at once, every `content_quota_read_seconds`: a writer
bucket's start waits for the read, and a batch that finds it due starts the next one and
checks the last, so a batch sends no statement for it and keeps its two Postgres statements,
the key read and the lease re-check. The read runs in a task of its own under the org's key
in the [tenant reserve](failure-and-recovery.md#tenant-reserve). An org can pass a limit by
what other processes write in that time. Until a first read lands, as when the shards do not
answer, a process checks nothing. A failed read is logged and tried again after
`content_quota_retry_seconds`, twice that after each further failure, up to the read
interval.

These quotas replace `knowledge_source_max_documents` in content namespaces: a source there
holds any number of documents, since its sync reads its stored copies by key. A Notion
workspace source still records at most that many page ids in its sync state, and a Slack
source keeps at most that many of the bot threads it left out. The per-document
`knowledge_ingest_max_chunks` stays. The knowledge writes' early document checks and the
usage reads keep reading `loom.org_usage_counts` until content namespaces serve writes.

## Change feeds

A Drive folder source in a content namespace reads its changes from Drive's change list in
place of the `modifiedTime >` listing every other folder source runs
(`server/knowledge/app/source_sync_content.py`); a source in any other namespace, and every
other kind of source, keeps its turn. The source's sync state in `loom.cursors` keeps the
change list's page token of each corpus it reads: the account's own, which brings the items
of the shared drives the account is a member of, and each shared drive item's.

A turn walks the folders its items reach, then reads each corpus's changes from its token,
an even share each of `content_source_feed_changes_per_turn` (10,000), up to the page that
passes it. The account's own corpus leaves out the files of a shared drive an item names,
which that drive's corpus reports. A changed file an item reaches is handled as a listed
one, newest first, an unchanged revision skipped. A file the list reports removed (deleted,
or no longer visible to the account), in the trash, or reached by no item has its copy
retired once a lookup confirms it gone; the turn reads those files' copies alone, at the
address the list gave or, for a removal that came with no file, by the file's id
(`sources.copies_of_files`). A folder that appeared under a recursive item since the tokens
last moved keeps its files' change times, so the turn lists it whole; one that left, or one
holding more files than a reconciliation's query lists, starts a reconciliation, or, while
one runs, another once it ends. The tokens move only once every change the turn read was
handled, so a turn cut short reads the same changes again. A token Drive no longer honours
(400 or 410) drops them all, and the next turn reconciles. A folder or shared drive item the
account no longer sees (404) is noted as a listing notes a shared drive it left: the other
corpora go on, and the turn retires nothing. A Drive push delivery still asks for a turn,
which then reads the change list; Notion's and Linear's webhooks carry no cursor and keep
asking for turns of the sources they name, mapped through the registration their address
names ([source push](source-push.md)).

A reconciliation is a full listing that may take many turns. It runs when a corpus has no
token (the first turn, a shared drive item added, a token refused), on a full sync request
(one made while a reconciliation runs starts it again) or a released held file, and whenever
a full listing is due as on any other folder source, every
`knowledge_source_sync_full_interval_seconds` (a day), which keeps the deletion clock within
its bound. Begun for any of these, it drops the tokens and takes new ones before its first
listing; one a moved folder starts keeps them, as their list has no gap. Either reads the
change list beside its listing on every turn, so a change made while it runs is read then.
It lists the files changed after its cursor, each query cut once it holds more than
`content_source_reconcile_query_files` (5,000) files and more than one stamp: a cut query
has listed every file up to the stamp before its last file's, and one whose files past the
cap share one stamp, which no cut divides, pages on until a later stamp comes. The cursor
moves there once the turn handled every file it listed. Each turn that moves the cursor
retires the stored copies whose revision falls in the span it listed and that it did not
list, once a lookup confirms each gone: a file's revision only moves forward, so such a
copy's file has changed since, and a later turn lists it, or has left the source. The turn
whose listing is whole to its end ends the reconciliation; a source's listing counts as
running until then. A reconciliation whose first turn lists whole is a full turn, as on any
other source; one over many turns records a full listing as of when it started, unless an
item was lost or a corpus's token was taken after its first turn, and then another follows.
A folder that moves while one runs leaves it going: the move came after it started, so its
full listing still holds as of then, and the next one, which starts as it ends, retires the
copies the folder took out of the spans already listed.

## Backpressure

A sync turn of a source in a content namespace does not start while its org's backlog passes
a bound (`server/knowledge/app/content_sync.py`):

- its embedding backlog passes `content_embed_backlog_pause_hours` (6) hours of its share of
  the drain: its queue rows on its shards under each namespace's serving model, parked rows
  left out, over the rows the drain settled for it per hour (`embed_queue_settled`, metered
  by the minute). The writer queues every chunk it writes under the serving model; a
  switch's backfill, queued under the new model alone at its versions' own times, is not
  counted: new writes drain ahead of it and its chunks have serving vectors, so a pause for
  it would stop the org's sync and protect nothing. Nor are rows under a serving model the
  process cannot embed, which wait for the switch's flip to delete them, as no pause brings
  it sooner: a namespace switching away from such a model counts the rows the writer queued
  under the new model, those with a row under the serving model at their time (the switch
  queues its own at its step's time), and a namespace waiting for its switch counts none
  (`content_backpressure.backlog_models`). On each shard the rate counts the minutes that
  began since its oldest such row there was queued, over the last hour at most: the drain
  could take each such row from its queued time and takes an org's newest rows first, so the
  org has had rows waiting there since then, and rows settled before then belong to a
  backlog that had drained. A shard read over less than a drain pass
  (`content_embed_drain_pass_seconds`) is left out, as its rows may wait for the drain's
  next turn there. Rows the drain settles none of make the backlog unbounded, so with the
  embedder down the org's turns wait until it answers. An org whose daily token budget is
  spent is not paused for it: its chunks wait for the next day and stay lexical;
- its oldest open job of the ingest and transcribe lanes has waited
  `content_extract_backlog_pause_hours` (1).

An org whose backlog cannot be read pauses as unread (`backlog_unread`), logged: every org
of the pass when the extraction lanes cannot be read, else that org alone, as does an org
whose spend against its budget cannot be read, while the pass goes on with the other orgs
and with every source outside a content namespace.

A pass reads which of its sources are in content namespaces in one Postgres statement, then
their orgs' backlogs once: a statement on each shard of each such org, and one per lane
filtered to those orgs. A prompt turn reads its own source's, once per pass for each
namespace and org. A paused source records the pause in its sync state under `backpressure`:
the backlog, its hours (null when unbounded), the bound and since when; the next turn that
runs drops it. A pause writes and drops nothing else: the changes a turn would have read
stay in the change list or the listing, and the queued chunks stay queued. A pass never
pauses a mirrored source, which no prompt turn serves: its copies are read only under a
permission listing younger than `knowledge_source_acl_stale_seconds`, which a paused turn
would let lapse.

Each turn of such a source also holds one of its org's `content_sync_org_turns` (4) turn
slots, the leases `content-turn-slot:<org>:<n>`, tried once each from one drawn at random. A
slot is a lease row, so the claim is counted across the cell; it is renewed while the turn
runs, and a killed holder's slot frees when its lease lapses, at the turn lease's TTL. While
every slot is held, the org's other sources wait for a later pass, and no other turn of the
org starts in that process until one of its turns there ends.
`knowledge_source_sync_concurrency` stays each process's cap. A source in any other
namespace takes no slot and is never paused.

The sync and request workers and `loom knowledge sync` pass these as the pass's content gate
(`source_sync.ContentGate`). ClickHouse-only and Lite have no content namespace, and the
gate sends them no statement.

## Restore

`loom content restore --shard <id>` (`server/knowledge/app/content_restore.py`) brings a
shard back from its backup and the [batch logs](content-writers.md#the-batch-log) written
since, so no acknowledged write is lost and nothing erased comes back. A dry run, the
default, prints the namespaces and the backup, and `--apply` runs it. A run records each
step it finished in the Postgres row `loom.content_restores` (`started`, `fenced`,
`restored`, `done`) and when it ended, at most one unfinished run a shard and org, and a run
started again goes on after its last one. A namespace already back is `active` and is not
restored twice. A run first sets each namespace a move put on the shard after its backup
back on the move's source copy ([moving a namespace](#moving-a-namespace)).

While a run is unfinished, the backup worker leaves the shard it restores and the shard it
restores into alone. It never backs up a shard a whole shard's run replaced, nor does `loom
doctor` report one overdue, and it deletes that shard's backups once the shard it was
restored into has one of its own ([backups](#backups)). A backup that started before a
shard's last restore ended is refused, since it lacks what that restore wrote back and one
taken while it ran can lack rows older than the logs a replay reads; the worker's first look
at the shard after the run starts a backup. So is a backup that started before the flip of
a move onto the shard whose drop its run claimed, while the namespace serves from the shard
([moving a namespace](#moving-a-namespace)), and one that started before the content tier's
cutover copy ended: the rows the copy wrote went through no batch, so neither that backup
nor the batch logs hold them ([the cutover run](#the-cutover-run)).

A whole shard restores into a new shard:

1. The target is checked before anything leaves service (step 2). The shard is closed to new
   namespaces, then every namespace on it is set `restoring`, its state read under its row's
   lock, so one a move or a drop took meanwhile is refused and one whose row is gone (its
   org deleted) is left out: reads leave it out and name it in `coverage`, and a write
   answers 503 `namespace_restoring`. The run takes every writer lease of those namespaces
   at once, each handed over by its live holder or taken after the full wait
   ([leases](content-writers.md#leases)), then reads each bucket count again and takes the
   leases of the buckets a change of count added meanwhile. Where the old service still
   answers, each namespace's `placement` row there is fenced `restoring` one generation up,
   so no holder lands a head insert after the replay starts.
2. The backup is restored as a new database, registered as a new shard that stays `closed`
   until the run ends; a run started again restores into that shard and refuses a
   `--warehouse`, `--database` or `--backup` naming another. On a warehouse Loom backs up,
   the run restores the database as `<database>_r<shard>`, which the warehouse must not hold
   yet, from the newest complete backup, or the one `--backup` names, on the lost shard's
   warehouse or `--warehouse`; ClickHouse reads an increment's chain back to its full
   backup. A restore whose `system.backups` row is gone, which a restart of the service or a
   read on another server of it brings about, fails, and the run started again restores
   anew, as does one an operator ended with `KILL QUERY`: a restore has no time limit.
   On ClickHouse Cloud the operator restores the service backup into a new service,
   which `--warehouse` names (`--writer`, `--search` and `--cloud-service` register it): a
   warehouse other than the lost one's, holding no registered shard, whose restore has
   brought the database. It is registered with one writer replica: record the least replicas
   the new service keeps with `loom content warehouse set` ([with a writer replica
   down](#with-a-writer-replica-down)). The service keeps every database's old name, so a
   `--database` other than the lost shard's is refused. `--backup` names the service backup,
   whose start the Cloud API gives, and the run drops the databases of the lost warehouse's
   other shards the service brought along, but any a shard of the new warehouse is
   registered in. The content migrations bring the database to this build's schema. Of this
   cell's namespaces the backup holds, those the directory no longer places on the shard (an
   erased namespace's old id, a deleted org's, one moved away) have their rows deleted, and
   their `placement` rows stay `dropped` with their names cleared; an id no directory row
   names also loses its batch logs, term statistics, [org lists](#org-lists)' records and
   leases. Each namespace that comes back is checked against its `placement` row
   (`content_placement.check_target`) and fenced `restoring` one generation up, as on the
   lost shard, so the passes that read the `active` row the backup brought leave it alone
   until it serves. Another cell's namespaces, which that cell's directory still places on
   the lost shard, have their rows deleted too, and their `placement` rows turn `dropped`
   with their cell kept: no directory, pass or erasure of either cell would reach that copy.
   So are the rows of every id the copy holds that no `placement` row there names and the
   run does not restore, read from every table but for the shard's own rows at org id 0, the
   metering worker's hour markers: a backup taken while a [move](#moving-a-namespace) copied
   onto the shard holds what it had copied and no `placement` row of it, whatever became of
   the move or its org since.
3. The namespaces come back smallest first, several at once, each as below.
4. The new shard takes new namespaces, and the lost one is `replaced`: no pass, backup or
   check reaches it again, and it is not restored again. Where its service still answers,
   the run then drops its database, as a move drops its source copy, since no erasure or org
   deletion reaches a replaced shard and the rows left there would outlive them. It tells
   that database from every shard that serves by their UUIDs, not by the warehouses' names,
   since two warehouse rows can name one service and a `RESTORE` gives the database it
   creates a new UUID: a database a shard that is not `replaced` is registered in (the
   target, or a later shard given the name the loss left free) is that shard's and is kept,
   through whichever row it was registered. Where another cell's namespaces still serve from
   the lost database, the run keeps it and deletes only this cell's rows there, their
   `placement` rows turning `dropped`. Where its `placement` table does not read, as in a
   damaged database, whether another cell's namespaces serve from it is not known, so the
   run keeps it whole. Where the service does not answer, the run ends without it: whether
   another cell's namespaces serve from the database is not known until it does. The run's
   report names what is left (`left_over`), and `loom doctor` names it while the service
   answers and still holds it, reading each replaced shard for at most 10 seconds. A run of
   `loom content restore` on the replaced shard, with no `--warehouse`, `--database` or
   `--backup`, does this step again, and its dry run names what it would remove. For a
   database whose `placement` table does not read, the doctor names the `DROP DATABASE` to
   run once no other cell's namespaces serve from it.

One org of a shard restores in place while the shard's other orgs keep serving. Its
namespaces are set `restoring` and fenced, and the run waits out the directory caches'
staleness bound (`acl_watermark_max_stale_seconds`) and the read timeout, so no reader that
still sees them `active` reaches a row the copy deletes. It restores the shard's backup into
a scratch database of the run's own on the shard's service, so two orgs of a shard restore
at once (a run started again restores the backup it started from and refuses a `--backup`
naming another), deletes the org's rows from every table but `writer_epochs`, `metering`,
`placement` and `vector_codes_org`, copies them back from the scratch database (`vectors` in
`content_version` order, so the parts stay in write order), and drops it. The org's
`metering` rows stay: they count the usage that happened, and its running counts are moved
to exact reads (below). Its `vector_codes_org` rows are not copied, since they go once its
sets do (below). A ClickHouse Cloud backup restores only into a new service, so one org of a
shard on ClickHouse Cloud is refused: such a shard restores whole.

Either way, once the rows are back and before any namespace serves, the sets of [org
lists](#org-lists) of this cell's orgs with rows in the backup are dropped, then those orgs'
org list rows on the restored shard and the restored namespaces' on their other shards, and
each org trains again. A whole shard's run drops them before any `placement` row changes,
while each row still names its org.

Each namespace, under its writer leases:

- Each of its buckets' batch log rows since an hour before the backup started, a margin for
  the writers' clocks, are read in head order, a page at a time: the namespace's buckets
  share `content_restore_page_rows` rows and `content_restore_page_bytes` of logged payload
  a read, and once the batches decided reach `content_restore_page_bytes` the replay inserts
  what they lack before it reads on, keeping only the versions it codes again and the heads
  of the batches whose outcome no record names. Each bucket holds the rows it read and
  parses a batch only when the replay takes it, so it also holds one parsed batch waiting
  for its turn. A batch has no size bound, so a read or a page passes its bound by at most
  one batch. Each namespace the run brings back at once reads and holds pages of its own.
  The batches are parsed, and the rows each page inserts are picked (the candidates, the
  leads their presence reads take, the rows the shard lacks), off the event loop, on a
  thread of the replays' own (`content_restore._REPLAYS`), one step at a time in a process;
  a move's replay picks its buckets' rows there too. The loop runs the statements and renews
  the leases, so no step holds the interpreter lock for long: a payload is parsed a row a
  call (`content_batch.rows_of`), the leads are sorted a slice a call
  (`content_replay.leads`), and a row's key is one string (`content_replay.joined`), as a
  set of a batch's keys is freed in one call. A closing row's payload is read up to its
  heads alone (`content_batch.heads_of`). The writers' build thread is not shared: a parse
  of a batch of 100 long documents takes about a second, which a take's close of a batch
  would wait for there.
  The buckets' batches go in one order, by when each was logged, a bucket's own in head
  order. A batch row is replayed when the bucket's next row records that it reached its head
  insert, or when no row records its outcome: its callers got no answer (`outcome_unknown`).
  One a record says did not land is skipped, so a write answered with an error never
  appears, and so is one above its epoch's lowest closing row. A closing row's `withdrawn`
  heads are inserted. Where a move off the shard flipped before the backup started and its
  set-back placed the namespace back there later (see [the target
  lost](#moving-a-namespace)), the rows are read from an hour before the flip instead: such
  a backup can hold the source copy as the flip left it, without what was written on the
  target since.
- A backup copies the tables one at a time while writes go on, so a batch can be in some
  restored tables and not in others. The replay inserts only what a table lacks: on a
  MergeTree table (`segments`, `vectors`, `chunk_terms`, `postings`, `pair_postings`,
  `dataset_rows`) a row whose key it does not hold, read by a prefix of the key; on `heads`
  a row whose key and `head_version` it does not hold. On a table versioned by insert time
  (`sync_entries`, `held_keys`, `hold_waits`, the access tables and the rest) it inserts
  each key's newest logged row of a page, pages in log order, so a key's newest logged row,
  which a copy in the backup can only trail, goes in last and replaces the others, a key
  logged by two buckets (a document's rows after a change of bucket count) included. A run
  started again inserts those rows again in the same order. `access_principal_groups` rows
  go in whole, since their bitmaps only union, and so do `embed_queue` rows, whose key holds
  the time the writer queued them, so a copy in the backup is the same row.
- `term_df` and `metering` are not replayed: a sum has no key to cut its copy by. The
  namespace's `term_df` counts are recounted from its postings
  (`content_recount.recount_now`) once its bitmaps are rebuilt (below), since the recount
  reads which chunks the namespace-wide bitmap holds, and its [term
  statistics](#term-statistics) are written whole before it serves, since the refresh leaves
  out a namespace that is not `active`. The drain's deletes of queue rows are not logged
  either, so the replay puts back the rows it settled since the backup, and a backup copies
  `embed_queue` and `vectors` at different times: the run deletes each queue row whose
  version is not live or whose chunk has a vector or a parked row under its model, a page
  of `content_restore_queue_page_rows` at a time, so the drain sends no chunk again and
  takes no count off twice. Its count of chunks without a vector under each model it
  queues under is then moved to an exact read of its chunks, as a change of model moves it
  ([unembedded chunks](#unembedded-chunks)), and its count of live documents to an exact
  read of its heads, as the daily recount moves it ([metering](#metering)). A whole shard's
  restore loses the usage rows the lost shard took since the backup, of every namespace on
  it: the bytes written, the tokens the drain sent, the stored bytes levels and the search
  CPU of those hours. Until the metering worker writes the next level, its orgs' stored
  bytes read the backup's, and their bytes written in the hour and the day's spend count
  only the rows the backup and the new shard hold.
- A user erasure that ran after a batch of unknown outcome may have found none of its heads.
  For each such bucket the run reads the org's user erasures that did not complete or fail
  more than an hour before the batch was logged, the margin of the writer's clock against
  the service's, and writes over the batch's versions what the erasure's step would have: an
  `erased` head for a version whose head is an erased user's, and `<erased>` in each person
  column that names an erased user. Of a document an active legal hold names it writes
  neither, but a `hold_waits` row per hold and erasure, which the release leg runs. Holds
  that cannot be read fail the run, which runs again. A failed erasure counts: a step it
  completed does not run again when it resumes.
- Each bucket gets a `writer_epochs` row above every epoch the shard holds of the namespace
  and every replayed head's, and the heads the run writes for user erasures go in that
  epoch, so the next holder's heads outrank every replayed one.
- No batch log carries the `erased` heads of the [legal hold
  rule](legal-holds.md#holds-on-content-shards), so a namespace whose holds' owner has a
  hold record, active or released, gets them again: the rule runs on each of its buckets
  with no placement guard, as the run's other inserts, and ends each version whose sealing
  key is gone and that no active hold keeps with an `erased` head one head version above
  that version's newest, below the next holder's epoch (`content_holds.rule_after_restore`).
- Its masking, compaction, evidence and retired-version purge watermarks start at the
  epoch, so the first masking pass looks at every head the restore left: an erasure whose
  earlier rows the backup caught before their mask is found by its erased head, and a
  version the purge had deleted that the restore brought back is purged again.
- Its listings are written again with their start at the epoch, so the mirrored reads of a
  source judged by its listings admit nobody until one completes; a worker-assigned source's
  copies keep the list times the restore brought back. Its sources' permission feeds take a
  gap at the restore's time, so a source judged by its feed admits nobody until a listing
  that started after it completes ([permission
  feeds](document-sources.md#permission-feeds)).
- Its spaces keep, under each model, only the newest generation whose complete row the
  restore brought back, the others' centres and code rows deleted
  (`vector_training.keep_complete`): a backup copies `vector_centres` and `vector_codes` at
  different times. A version a replayed head moved to another group (a narrowing, a
  widening, a restore) is coded again from its stored vectors, every live vector with no
  code row gets one (`vector_training.cover`), and every bitmap row is rebuilt with its
  count of code rows.
- It is `active` two generations above the one it was restored at, in the directory and in
  every `placement` row of it, on the new shard after a whole shard's restore, and its
  leases are handed back.

The run brings the namespaces back several at once, smallest first, under one bound of
`knowledge_content_recount_now_concurrency` (8 by default) statements at a time. A
namespace's steps hold one slot, and during its `term_df` recount the statement that plans
its term ranges, then each of the ranges, holds one instead. No more namespaces are under
way than the bound, nor than `pg_pool_max_size`: a namespace's steps hold one pooled
Postgres connection at a time, and past the pool a step could wait out
`pg_statement_timeout_ms` for one and fail, leaving its namespace `restoring`. A freed
statement slot goes to the statement that has waited longest, so a namespace's next step can
wait behind every range another has queued; the run never has more statements under way than
the bound. The bound is at most `ch_pool_maxsize` when that is above 0: past the ClickHouse
pool a statement would wait for a pool slot and be refused. Each namespace serves once its
own steps end, while the others go on.

The `term_df` recount reads the term ranges of the [daily recount](#the-daily-recount) and
writes each range's corrections once it has read them. The ranges' terms are disjoint and
each statement reads only its own terms' `term_df` rows, so every range writes the rows,
under the deduplication token, it would write with the ranges read one after another. The
first range that fails cancels the namespace's others, no range of it starts after it, and
its recount fails. A cancelled range's insert may have landed: the run started again reads
that range as exact and writes nothing for it, and an insert sent again under its token adds
nothing. A split's step 6 and a cutover recount one namespace the same way, up to
`knowledge_content_recount_now_concurrency` ranges at once, and the namespace serves only
once every range has ended.

The content scale gates hold a restored shard to serving within 4 hours
(`bench/content_scale_gates.py`). A shard of 10^9 chunks holds about 7.4×10^10 word
postings, 74 a chunk (pair postings have no `term_df` row), and a range's statement reads
about 2×10^6 postings a second on 8 threads: one statement at a time takes about 10.3 hours,
37,000 s, and 8 at a time 4,625 s, 77 minutes, whether the shard holds a few namespaces of
many ranges or many of one range each, such as 10^4 namespaces of 10^5 chunks. With the copy
of a 5.6 TB shard, 93 minutes at 1 GB/s, and minutes of batch log replay, a restored shard
then serves in about 2.9 hours. The 4 hours leave the recount about 137 minutes, which takes
about 9×10^6 postings a second, 5 statements at once, so 8 keep about an hour of margin,
shared with the namespaces' other steps, which take the same slots. At 8, a split of half a
shard recounts 3.7×10^10 postings in about 39 minutes of its writers' pause.

Those times assume writer replicas of at least 2 × 32 vCPU for the run. A statement keeps
the measured rate only where it gets its 8 threads: 8 at once need 64 vCPU and about 8 GB of
memory, a statement peaking near 1 GB as its join and grouping spill past 256 MB. A whole
shard restores into a service whose writer replicas are scaled so, and scaled back once the
run ends, about 192 vCPU-hours a shard restored; a split's target is scaled the same way
before its step 4. On writer replicas of 2 × 8 vCPU each, 8 statements share 16 vCPU: at
best about 4×10^6 postings a second, about 5 hours for a whole shard, since more statements
on the same cores only queue. The writer replicas the recount runs on take the shard's other
writes meanwhile, and those writes slow, whichever run recounts: an org's restore runs in
place while the shard's other orgs write, a split's target serves its other namespaces, a
whole shard's restore serves the namespaces already back while the others come back, and a
cutover, which runs while its own cell serves nothing, slows the namespaces another cell
serves from the shard. At 1 the statements run one after another. The commands read the
setting from their own environment or settings file, not from the deployment's runtime
overrides.

The content scale gates judge a full shard of the layout whose recount gains only from the
namespaces at once: 10^4 namespaces of 10^5 chunks, each one range at the default
`knowledge_content_recount_range_postings`, restored on writer replicas of 2 × 32 vCPU at
the default 8, by a process whose `pg_pool_max_size` is at least 8 so that 8 namespaces are
under way. They fail a run set up otherwise (`bench/content_scale_gates.py`).

A namespace whose step fails is logged as it fails while the others go on, and stays
`restoring`, named in `coverage`, if it failed before it was set `active`. The run then
fails with the error of the smallest namespace that failed, leaving the namespaces not yet
back `restoring`, and the run started again goes on. Every statement on a shard goes
through its `ContentShardClient`, under the decision settings.

## Moving a namespace

`loom content move --namespace <org>/<namespace> [--to <shard>]`
(`server/knowledge/app/content_move.py`) moves a namespace to another shard while it serves:
to the shard `--to` names, which may take it (`check_shard_for`, `check_target_shard`), or
by default to the one a new namespace of the org would go to of the others, its dedicated
shard when it has one. A dry run, the default, prints the buckets, the source and target
shards, and `--apply` runs it. A namespace spread over shards moves a range of its writer
buckets at a time, a [split](#a-namespace-larger-than-a-shard). The Postgres row
`loom.content_moves` records each step finished (`started`, `copied`, `caught_up`,
`flipped`, `dropping`, `dropped`), the insert-time watermarks and when the move flipped and
ended, at most one unfinished move a namespace, and a run started again goes on after its
last step. A move an erasure aborted stays unfinished until its target copy is `dropping`
(below); a run that finds one finishes that, then starts a new move.

1. The directory row turns `moving`, its target entries naming the target
   (`content_directory.start_move`), in the transaction that writes the move's row. Reads
   and writes go on at the source; no training starts there (`vector_training._active`).
2. Once no training runs on the source, each table that carries `ins_time` is copied up to
   the source service's clock at the step's start, `t0`, `content_move_range_seconds` of
   insert time a statement, counted from the epoch. One read of the source names the spans
   that hold a row, and the empty ones are skipped, such as the years between the queue's
   parked rows, at the epoch, and the rest. A copy is an `INSERT … SELECT` on the target's
   writer service that inserts the source's rows of the range whose hash of every column the
   target lacks there, so one sent again adds nothing. It keeps every row it inserts
   (`optimize_on_insert = 0`), as the check counts them: a replacing table's insert would
   keep one row a key. On one service it reads the source's database; across services it
   reads through `remoteSecure` (`remote` without TLS) at the source writer's native port
   (`content_move_native_port`, else 9440 for 8443 and 9000), with the deployment's
   credentials passed as query parameters. Each range is then checked: of the source's
   distinct rows in it, how many the target lacks, which must be none, else the range is
   copied again, up to `content_move_check_attempts` times, past which the run stops. The
   check compares rows, not a count and a hash of each side: a source row a merge replaced
   since its copy is not read, so a target that also holds it passes. `postings`, then
   `pair_postings`, which carry no `ins_time`, are copied the same way once `t0` is read, by
   ranges of `content_move_postings_rows` of the source's rows of the table in the order of
   their key's `term`, `level` and `doc_key8`. A read of the source in that order finds the
   key each range ends at, so the corpus term every chunk has, or a common word, spreads
   over several ranges, and no statement holds the hashes of more of the target's rows in
   memory than a range and the rows of one document that share its last key. These ranges
   are not checked: the source takes writes meanwhile, which no insert time bounds, and step
   3 replays every posting and pair the writers logged after the copy read.
3. The ranges again from `t0` less the send bound up to the clock now, `t1`: a row inserted
   before `t0` lands within the send bound. The postings and pairs come from the [batch
   logs](content-writers.md#the-batch-log) the writers wrote since an hour before `t0`, what
   the target lacks of them by key, as a restore replays them: a term row carries no insert
   time to range on.
4. The run first checks the target as the flip does (`content_directory.check_move_target`),
   so a target that may not take the flip stops no write. Every writer lease of the
   namespace is handed to the run, or taken once it expired
   (`content_writer.operation_leases`); a write meanwhile answers `writer_starting` with its
   `retry_after_s`. A holder that never answers bounds the wait at twice the TTL plus the
   send bound, past which the run stops with `WriterStarting` and a run started again takes
   them again.
5. Under the leases, where no write lands, the ranges from `t1` less the send bound to
   each table's last row, `embed_queue` whole, since the writer process stamps its
   `ins_time` and its clock may run ahead of or behind the source's, and the postings and
   pairs logged since an hour before `t1`.
6. The rows no range copies, each of the target's rows of the namespace deleted first:
   `term_df` as one summed row per (term, level), the metering hours before the source's
   current one, and `access_principal_groups` whole, whose merges fold several inserts into
   one row. Then the target's rows are made whole as a restore leaves them: its queue rows
   the drain has nothing to send for deleted, as the drain's deletes on the source are not
   copied, and its counts of chunks without a vector moved to exact reads; under each model
   the newest complete generation kept, every live vector coded (`vector_training.cover`)
   and every bitmap rebuilt from the copied groups and members with its count of code
   rows; its masking watermarks at the epoch, so the target's first pass masks every head
   copied, ended versions' postings among them; and its term statistics written whole from
   the target's `term_df` (`content_term_stats.refresh_namespace`), so the planner's first
   read after the flip finds them. The org lists list its code rows again on the target
   ([org lists](#org-lists)); the passes' own rows start from nothing there. The ledger
   needs no replay within one cell: the namespace's source keys are in the cell's Postgres,
   which both shards' writers read.
7. The flip: the target's `placement` row `active` one generation above the namespace's and
   every row of its ids either shard holds, since a move back finds the `dropped` row its
   last move left; then, in one Postgres transaction, the directory row `active` on the
   target at that generation (`content_directory.flip_move`, which refuses a row no longer
   `moving` as the run read it, and a target shard that is not `active` or has an unfinished
   restore, whole or of the namespace's org) and the move `flipped`, at the target service's
   clock; then the source's row `draining` at that generation. The leases go back, and each
   bucket's next holder starts an epoch above every one the target holds. A flip cut short
   before its commit leaves the namespace on the source, where reads and writes go on, as no
   row they check changed; one its transaction refused gives the leases back at once. One
   that fails from the commit on keeps the leases until the directory caches' staleness
   bound passed, so no write lands on the target while a reader may still read the source as
   `active`; a run started again writes the source's `draining` row first.
8. A reader that still has the old row finds the source `draining` and reads the directory
   again ([stale readers](#stale-readers), `content_placement.served`). Every erasure step's
   batch of a bucket the move took writes its heads on the source copy too until its drop: a
   user erasure's batch inserts its `erased` heads there under the placement guard, which
   admits them on a `draining` row (`content_placement.head_guard`), before its own on the
   target, and the masking pass masks the source copy as it masks a served one. A source
   copy that refuses them once its drop began is left; any other failure fails the batch
   before its heads land on the target, so the step runs again on both copies. A namespace
   erasure under a hold does the same with the `held_keys` rows it writes through the
   namespace's writer, and the [hold rule](legal-holds.md#holds-on-content-shards), which
   that erasure and a hold's release write, runs on every bucket the move took of the source
   copy as it does on the target; a copy whose guard refuses it once its drop began is left.
9. Once a complete backup of the target that started after the flip exists, the run claims
   the drop: the move `dropping`, in a transaction that holds the namespace's directory row
   lock, finds the row still serving the moved buckets from the target and finds no
   restore of the target unfinished, whole or of the namespace's org
   (`content_moves.claim_drop`). Then the source's row turns `dropping` one generation up,
   after the directory caches' staleness bound and the longest read, so no reader that
   found the source copy before the flip is still reading it. The masking pass drops the
   copy, keeping its batch logs, term statistics and leases, which the target's namespace
   still writes, and leaves an id-only `dropped` row whose `cell` names this cell. Where
   Loom backs the target up, a run that finds no such backup starts one; where ClickHouse
   Cloud does, `--backup` names a done one. A run that ends before the drop says what it
   waits for in `waiting`.

Under the Postgres authority every shard statement of a move goes through a
`ContentShardClient`, with the decision settings, and each copy's deadline is
`content_move_statement_seconds`.

A move drops the source's metering rows of the hour open at the flip, and the metering
worker's later rows of it there: the target counts that hour from the flip on, the rate
quota reads its written bytes as such, and the hours before it move.

**Erasure during a move.** A user erasure before the flip writes on the source, and its
heads are copied as any row is. Each of its pages reads the directory row again after its
reads and before its writes, so a flip since fails the step, which runs again on the target
([a namespace larger than a shard](#a-namespace-larger-than-a-shard)). A namespace erasure
reads the namespace's row again before it drops it. One found `moving` has its move aborted
under the namespace's leases, which the run holds from step 4 to the flip, so no flip comes
after: the directory row `active` on the source and the move `aborted` in one transaction,
and the leases go back. Then, without the leases, it waits until the write the run last
announced on the move's row answered or its deadline passed (a run announces each before it
sends it, and stops once the move is aborted), marks the target's `placement` row of the
namespace `dropping`, which the target's masking pass drops, and ends the move
(`content_move_abort`), or only ends it where a restore replaced the target; an erasure or a
run that finds the move aborted and unfinished does that part first. The erasure then drops
the namespace as any: the key step reads the row under the leases, refuses one that turned
`moving` since, which the saga runs again, and takes the shards and generation of a move
that flipped while it waited for the leases; a move refuses to start while the key step is
marked. After the flip, until the drop, the erasure marks both copies `dropping`, and the
key step's transaction ends the move `dropped`; a run started after it starts a new move. An
older build's erasure leaves the move open: its next run, a set-back or a whole restore of
its target ends it `dropped`, as that build's do ([rolling upgrades](rolling-upgrades.md),
rule 1434). A target that still drops a copy refuses a move to it until its masking pass.

**An org deletion during a move.** The deletion's content key step aborts an unflipped move
and drops what its target holds, as a namespace erasure does, and marks a flipped move's
source copy `dropping` as well as its target, until the move drops it ([deleting an
org](#deleting-an-org)). The move's rows stay until the content shard step, which waits for
the masking pass to drop every copy of the org's namespaces on the pooled shards, and then
deletes them with the directory rows. A run that finds the namespace `dropping` under its
id, as an org deletion leaves it and a namespace erasure under a hold does while it runs,
leaves the source copy as it is and says so in `waiting`.

**The target lost.** Until the drop's claim no backup or batch log of the target may hold
the rows the move copied. A restore of the target, whole or of the namespace's org, sets
each such namespace back on its source copy (`content_restore.set_back`) once its run row is
written, which it writes under a lock on the shard's registry row
(`content_directory.lock_shard`): a flip reads that row under a share lock and refuses a
target with an unfinished restore, so it either commits first and the restore finds it, or
does not flip. Setting back means `restoring`, the source copy fenced, the batch logs
written since an hour before the flip replayed there, its derived rows made whole and its
term statistics written whole as a restore brings a namespace back, then `active` on the
source two generations up; its rows on the target turn `dropping` where the target answers,
and the move ends `reverted`, so a move started again copies the namespace afresh; an
erasure of the namespace once it serves from its source again may end the move `dropped`
first, and the set-back leaves it so. Before the set-back reads the source, it reads under
the namespace's directory row lock whether a whole restore of the source is unfinished, and
if one is, ends the move `source_lost`, as that restore keeps no copy of a namespace placed
elsewhere (below), and reads nothing from the source, whose service may be gone. So two
whole restores whose shards are the sources of each other's moves both go on once both run
rows are written. Where none is unfinished and the source does not answer the read, the
set-back refuses with the error and names the source's whole restore, which goes into
another warehouse, as the lost one's does not answer either ([restore](#restore)). The
restore run again goes on once the source answers, or ends the move once that whole restore
has written its run row. A source that answers the read with an error is not lost: the error
fails the run. Once the set-back started, it refuses a source shard that is not `active`
(`content_directory.check_set_back`), or, where a whole restore of it wrote its run row
meanwhile, refuses until the restore runs again, which then ends the move. It reads this in
the transaction that turns the row `restoring` and again in the one that places it on the
source, under a share lock on the source's registry row. A whole restore writes its run row
under that row's lock before it reads the shard's namespaces, so it finds the namespace
placed back, or the set-back refuses. A restore of one org on the source is no bar: it
restores only the namespaces the directory places there, which the set-back's is not until
it ends. A later restore of the source from a backup that started before the set-back ended
replays the namespace's logs from an hour before the flip. The source copy is fenced whether
it is `draining` or still `active`, as it is where the flip committed and its `draining` row
did not land. The source copy has one owner: the set-back reads the move's step under the
namespace's directory row lock, in the transaction that turns the row `restoring`, and the
drop's claim takes that lock and refuses a row that no longer serves from the target. The
claim also reads the target's registry row under a share lock and waits while a restore of
the target, whole or of the namespace's org, is unfinished, so a restore whose run row came
first sets the namespace back, however often it is run again. A namespace whose drop the run
claimed first is left to the restore, which refuses a backup that started before the flip of
such a move when it writes its run row, while the namespace serves from the shard
(`content_moves.check_backup`): only the target and its backups since the flip hold what the
move copied. A whole restore points a claimed move at the shard it restored into, in the
transaction that sets the target `replaced` (`content_moves.retarget`), and the run goes on
with the drop from there; that transaction ends `dropped` instead one whose namespace an
older build's erasure renumbered and left open, which the report does not name. No worker
runs a move, so the restore's report and its dry run name the namespace of each move it
points (`moves_to_finish`): its source copy stays, and every erasure batch of it writes
there, until `loom content move` runs the move again. They read the claimed moves on the
shard the move points at, so a run stopped after that transaction and started again names it
too, and keep those that flipped by the time the backup started, so neither names a move
that flipped onto the new shard after that transaction. A run that finds the namespace set
back, or being set back, writes nothing on the source copy. A restore of one org ends there
when every namespace it had on the shard was set back, without restoring the backup. A
backup of the target taken before a flip holds what the move had copied and no `placement`
row of it, so a whole restore of the target also deletes the rows of every id that no
`placement` row there names, without reading the move's row, which an org's deletion
deletes. A move onto a target a whole restore closed does not flip; once the restore
replaced the target, a move onto it that had not flipped ends at its next run, which aborts
it under the namespace's leases and starts a new one, or at a namespace erasure, and neither
reaches the lost shard.

**The source lost.** After the flip the namespace serves from the target, but until the drop
every erasure batch of it also writes on the source copy, so a source that does not answer
fails those steps, which the saga runs again. A whole restore of the source shard deletes
what its backup held of the namespace, as of any namespace the directory no longer places
there, and in the transaction that sets the shard `replaced` it ends each flipped move off
the shard (`content_moves.end_from`), so the steps then run on the target alone: a move
whose drop was claimed ends `dropped`, and one whose drop was not ends `source_lost`, as the
target holds the only live copy of what it copied, maybe in no backup of the target yet. A
restore of the target, whether its run row came before or after the move ended, sets no such
namespace back and does not refuse a backup older than the flip: it lists the namespace in
its report's `sole_copies`. One whose set-back finds the source's whole restore unfinished
ends the move itself, and one whose set-back was under way when that restore wrote its run
row fails and ends the move when it runs again. A restore of one org keeps the namespace's
rows on the shard, deletes and copies back only its other namespaces, and replays the
namespace's logs onto its rows as it brings it back; a whole restore brings the namespace
back from its backup and the logs like the rest. Where that backup started before the move
copied the namespace, as it can while both shards are lost before a backup of the target
holds the copy, the namespace comes back without the rows the move had not copied when that
backup started and that were written over an hour before it: the source's backup holds them,
but the source's restore deleted them as of a namespace placed elsewhere, and no restore
brings them back.

**An org moving between cells.** A namespace move is how an org's content reaches a shard
another cell holds: its runner writes the target's `placement` row naming the namespace's
current cell, so its writers, holds and passes stay with the cell that serves the org until
`loom cell move` switches it. The org's dedicated shards are registered at the new cell
under their ids before the move, and the switch moves each namespace one generation on and
names the new cell in its `placement` rows ([moving an org](cells.md#content-shards)).

## A namespace larger than a shard

A namespace whose chunks pass what one shard holds (`content_shard_chunks`) spreads over
shards by writer-bucket range: its directory row's `shard` list holds one entry a shard,
each a contiguous range of its writer buckets ([the
tables](content-directory.md#the-tables)). Its bucket count is a multiple of its shard
count, with at most 64 buckets on any one shard and no cap on the total, so a bucket never
spans shards (`content_directory.check_ranges`). A namespace has no size cap: a connector's
source does not choose its size. `loom content status` and `loom doctor` name each namespace
that holds more chunks on one shard than a shard holds, from the chunks the metering worker
wrote, with the command that spreads it.

A split moves the writer buckets at the start or the end of one shard's entry to a shard
that holds none of the namespace; the shard it leaves keeps the rest:

```bash
loom content buckets --namespace acme/docs --count 16 --apply
loom content move --namespace acme/docs --buckets 8-15 --apply
```

The first command sets the bucket count the next split needs ([a change of bucket
count](content-writers.md#a-change-of-bucket-count)), each shard keeping the same document
keys; the second moves buckets 8 to 15 by the [move's steps](#moving-a-namespace), which
differ in these ways:

- `--to` defaults to the shard a new namespace of the org would go to, of those that hold
  none of the namespace, and the source is the shard that holds the buckets.
- Each copy and check reads the rows of the range's document keys
  (`content_directory.bucket_keys`), by `doc_key`, `postings` and `pair_postings` by
  `doc_key8`, and the rows of both replayed from the batch logs are kept to those keys too.
  Of `document_blobs` each copy and check reads the originals of its insert-time range that
  the range's heads name (`content_sha256`), and of the heads only those that name one of
  them. The tables no document key places are copied whole, and the source keeps them:
  `access_members`, `sync_entries`, and `access_groups` and `writer_epochs`, whose bucket
  numbers name other documents after a change of bucket count. The kept buckets' writers go
  on inserting into those and into `document_blobs`, so step 5 reads them up to the source's
  clock as it starts, past every row the moved buckets' stopped writers wrote, and not to
  their last row.
- No code row or centre is copied. The target trains its slice's centres from the vectors
  copied once they pass `content_exhaustive_rows` (`vector_training.train_uncoded`), and
  codes each vector (`vector_training.cover`); steps 3 and 5 code again each version whose
  logged heads moved it to another access group or made it live
  (`content_restore.code_recoded`). Each insert is announced on the move's row as every
  target write is, so a namespace erasure that aborts the move waits for it.
- Step 4 takes the moved buckets' leases. The flip takes every other lease of the namespace
  too, since it raises the generation of every shard's `placement` row, which every head
  insert checks ([the shards' `placement`
  rows](content-directory.md#the-shards-placement-rows)).
- Step 6 copies `access_principal_groups` whole, whose rows hold groups of every bucket,
  then rebuilds every bitmap on the target from the copied groups and members. It copies no
  `term_df` row or metering hour: the target's `term_df` and live documents are recounted
  from what it holds (`content_recount.recount_now`, up to
  `knowledge_content_recount_now_concurrency` term ranges at once; see [restore](#restore)),
  and its term statistics written whole from that count.
- The flip writes the target's `placement` row before the directory commits the new entries
  and every other shard's row `active` at the new generation after it, the source's
  included, and the move's row records the source's clock under every lease (`drop_before`).
  Still under every lease, it then inserts on the source, negated, each (term, level) of the
  target's `term_df` and the target's count of live documents, so the source's counts and
  the term statistics fed from its `term_df` changes leave the moved buckets out from the
  flip on. The source's [daily recount](#the-daily-recount) waits for the drop, since it
  would count the moved buckets' rows again.
- Step 9 waits for the target's backup and the readers as a move does, claims the drop,
  then takes the moved documents' summed members out of the [org lists](#org-lists)
  (`org_lists.take_out`), deletes the range's rows from the source
  (`content_moves.drop_buckets`, the governance journal's `content.move` path), and marks
  the source's counts for the recount, which corrects what a run cut short between the
  flip's commit and its counts left. The originals go first, each only where no head of the
  rest of the namespace names it (`content_moves.drop_blobs`), and only those inserted
  before `drop_before`: every head that names one had landed by then, and a kept bucket's
  writer, which lands an original before the head that names it, inserts later ones after
  it. The kept buckets' writers go on throughout.

Each shard holds the namespace's slice for its buckets, with its own centres, trained under
the lease of the namespace's lowest writer bucket on the shard ([training](#training)). An
access group's index comes from its bucket's own range ([access groups](#access-groups)), so
a split keeps every index and its copied bitmaps. A write goes to its bucket's writer on
that shard, a get to its document's shard, and a search sends its candidate and text
statements to each of the namespace's shards and sums `term_df` over them as over several
namespaces, so a spread namespace counts once a shard in a search's statements. Every read
that reaches several shards (a search's legs, a list, a grep) keeps on each the documents of
its buckets there (`content_directory.owned_keys`, `vector_codes.owned_term`), so from the
flip the source copy of the moved buckets serves no read while it waits for its drop.

A document erasure runs on its document's shard, a namespace erasure on every shard of the
namespace, a restore on each shard as on any, and the residue census reads every shard the
directory row names. A user erasure, and the hold release leg's run of its waits, read on
each shard only the documents of its buckets there, so from the flip they read the moved
documents' heads and holds on the target alone, and the writer copies the step's heads to
the source copy (`content_writer._send_to_source_copies`). A namespace erasure under a
document hold reads the versions that lack a kept key on the shard of each document's bucket
alone, and the writer copies a moved document's kept keys to the source copy too. Each page
of a user erasure reads the directory row again after its reads and before its writes: a
flip or a restore since fails the step, or the run, which runs again on the row as it is
then. A target lost before the split's drop is claimed sets the moved buckets back on the
source (`content_restore.set_back`), which stays `active` for the rest.

Between the flip and the source's drop and recount:

- The source's count of chunks without a vector still counts the moved buckets.
- The source's bitmaps keep the moved groups' indexes, which no code row it serves matches.
- The source's embedding drain may still embed chunks of the moved buckets; their vectors
  leave with the drop. The source keeps their queue rows, which it needs again when a lost
  target sets the buckets back on it.

A restore of a shard of a spread namespace, whole or of its org, deletes from the restored
copy the rows of the buckets another shard holds, as a split's drop deletes them, its
originals only those inserted before the copy's clock, which the run reads under the
namespace's leases (`content_restore._drop_unowned`): a backup taken before a split's drop
holds the moved buckets' rows, which no later erasure of them would reach there. A whole
restore of the source replays the kept buckets' logs from an hour before its backup started,
not from the flip, which only a set-back needs (`content_moves.set_back_flip`), and ends the
split, `source_lost` before the drop's claim and `dropped` after it
(`content_moves.end_from`). A restore of one org on a split's source does not start until
the split's drop is claimed (`content_moves.check_no_split`, read under the shard's lock,
which a split's flip reads its shards under): it would put the backup's copy of the moved
buckets in place of the one a lost target sets the buckets back on, and a set-back replays
the batch logs from an hour before the flip alone.

A split's pause is steps 4 to 7, which read the rows written since `t1` and recount the
target's `term_df` from what it holds, about 39 minutes for half a full shard with 8 ranges
at once on a target scaled for it ([restore](#restore)). The content scale gates hold a
split's pause to an hour, and a whole namespace's move, which recounts nothing, to 5 minutes
(`bench/content_scale_gates.py`). A user erasure's page that meets the pause runs again
without counting the erasure's attempt ([erasure](#erasure)). A split's candidate statements
stay one a shard: no key range splits one shard's statement, and the lever on a statement's
cost is the chunks a shard holds.

## Registries

The shard tables are named `content.<table>` in the registries:

- The erasure census lists every one in `CONTENT_SHARD_SUBSTRATES`
  (`server/erasure/store/census.py`) with its namespace predicate on `ns_id`, its user and
  speaker predicates, and no session step. A user's rows of `segments`, `postings`,
  `pair_postings`, `vectors`, `vector_codes` and `chunk_terms` are those of the user's
  heads, read within the org's range of `heads`, since tenants share a shard: postings,
  pairs, vectors, vector codes and chunk terms carry no identity, and a read of `segments`
  names the versions it reads, as its key leads with them. Postings and pairs match the
  heads' keys cut to their first 8 bytes. The cell's residue census never reads them. A
  namespace's drop deletes its rows from every table but `placement`, whose `dropped` row is
  not residue: it keeps the namespace's ids from being issued again ([content
  directory](content-directory.md#ids)). `CONTENT_NO_MEMORY_CONTENT` names the tables that
  hold ids, marks and counts only, `hold_waits` and `pass_sets` among them.
  `content_tables()` takes the rest. `document_blobs` takes the predicates of the cell's
  `loom.document_blobs`: an original's sealed rows are shared by every upload of the same
  bytes, so they have no user predicate, and the uploader is in the cell's upload records
  (`loom.blob_uploads`, or Postgres `document_uploaders`).
- `PERSON_ID_TABLES` names `heads` and `discussion_turns` with the speaker rewrite, and the
  access tables with the reason a person erasure removes words, not access.
- `label_scope.CONTENT_HEAD_TABLES` holds `heads`, which carries the four head columns;
  every other content table is in `UNLABELLED_TABLES`, read only through its head.
- The governance guard names a table of a statement sent through a shard's client
  `content.<table>` (`ContentShardClient.journal_database`), and so does the removal-path
  scan for a bare table in a module that names the client
  (`tests/unit/test_governance_removal_paths.py`). The guard watches the content tables
  among them through `content_tables()`; a path that deletes on a shard names the tables it
  deletes from in its rule.
- The fault gate's census (`scripts/gates/testsupport/fault_gate/census.py`) names each
  table no fault case covers yet with the change whose cases will; the recount's case covers
  `postings` and `term_df`, and the term statistics refresh's row gives the reason
  `term_changes` needs no case.
