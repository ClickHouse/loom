# Vector index methods

A vector search method is chosen per vector class and scope: the class is the kind of
vectors (`documents`, `memory`, ...), the scope a part of one namespace's vectors of that
class. This page covers the classes, the methods each serves, the state rows that hold a
choice, the status `knowledge.vector_search_status` answers, and what
`knowledge.vector_search_set` checks, weighs and writes. The code is
`server/core/vectors/index/` (classes, methods and the budget) and
`server/knowledge/app/vector_search_option.py` (the two ops). How a graph is stored, built
and searched is in [ClickHouse](clickhouse.md#vector-storage); the operator's view is
[document vector search](../features/document-vector-search.md).

## Vector classes

Every vector column belongs to one vector class, the unit a vector search method is
chosen for, or is excluded with the reason no method applies to it
(`server/core/vectors/index/classes.py`; `tests/unit/test_vector_classes.py` fails on a
float-array column of `schemas/schema.sql` the map does not name, the state of an
aggregate function included):

| Class           | Columns                                                                                                                                                                        |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `documents`     | `chunks.embedding`, `chunk_ivf.embedding` (its coded copy)                                                                                                                     |
| `memory`        | `memory_embeddings.embedding` and `.memory_key_embedding`, `memory_chunks.embedding`                                                                                           |
| `code`          | `code_chunks.embedding` (and the table of each `LOOM_CODE_VECTOR_TABLES` label), `code_chunks_prefix.embedding`, `code_summaries.embedding`, `code_answers.question_embedding` |
| `conversations` | `conversation_embeddings.embedding`, `session_summaries.summary_embedding`                                                                                                     |
| `entities`      | `entity_vectors.entity_embedding`, `entity_summaries.summary_embedding`                                                                                                        |
| `tracker`       | `qa_item_embeddings.embedding`                                                                                                                                                 |
| `other`         | `categories.embedding`, `query_nodes.embedding`                                                                                                                                |

Excluded: the graph tables `chunk_vectors` and `memory_vectors` and their staging
tables (copies of a class's column), `embedding_cache` (provider embeddings kept by
text, which no search ranks), `vector_centroids.centroid` (the means of a clustered
copy's vectors, read whole into the process to route a query),
`knowledge_catalog_index.embedding` (catalogue card lines, compared whole),
`events.embedding` (the request telemetry stream, whose rows record that a call ran; no
writer fills the column and no search ranks it), and lists of scores or confidences that
are not vectors (`search_trace_log.returned_scores`, `code_search_trace.returned_scores`,
`discussion_turns.turn_confidence`, `events.scores`).

## Methods

| Method        | Reads                                                                                   | Served for           |
| ------------- | --------------------------------------------------------------------------------------- | -------------------- |
| `exact`       | every vector at full precision                                                          | every class          |
| `codes_first` | the Quantized codes of every vector, then the best candidates at full precision         | every class          |
| `hnsw`        | candidates from a graph loaded in ClickHouse memory, ranked at full precision           | documents and memory |
| `ivf`         | the clusters of the coded copy nearest the query, codes first, ranked at full precision | documents only       |

A request may also name `brute_force`, the class's scan: `codes_first`, or `exact` for a
class whose tables carry no codec. A set answers the method it resolved to in `applied`
(`field` `method`, `requested` `brute_force`, `served` the scan). `default` clears a
scope's override: its row then holds the word `default`, and the scope follows the class
default, a later change of it included. A method a class does not serve is refused
(`method_unavailable`).

Each class has a default method, the live platform setting
`LOOM_VECTOR_METHOD_DEFAULT_<CLASS>`: `hnsw` for documents and `codes_first` for every
other class, which reads a table whose column carries no codec (`code_chunks_prefix`,
`query_nodes`, or every table of an install without the codec) exactly. A setting admits
only the methods its class serves. No build begins for a scope whose row does not name
`hnsw` or `ivf`. A document search ranks a namespace with no `method` row by the documents
default, and `hnsw` or `ivf` there by the class's scan
([a search through the index](clickhouse.md#a-search-through-the-index)). A memory
search and a write's conflict check candidate read rank a scope with no memory `method`
row by the memory default, and `hnsw` there by the class's scan ([vector methods of memory
scopes](memory-architecture.md#vector-methods-of-memory-scopes)); an `exact` memory
default also turns the codes-first read of a memory search's main fact leg off. No
search reads the other classes' defaults. Only a platform admin changes
a default (`/v1/admin/settings.set`); an org admin who asks is refused with a 403 that
names the setting as a platform setting, and so is one who asks to change the memory
budget, the org share or any other deployment setting.

## Scopes and their state rows

A scope is `''`, the whole namespace, for every class but memory, and `agent:<agent>`,
one agent's conversations, for `conversations`. Memory's scopes are `private` and
`shared`, the two scopes of its rows, and `chunks`, the namespace's memory chunks, which
follow them ([memory scopes](#memory-scopes)). The set refuses any other scope
(`invalid_scope`), and `chunks` (`scope_not_settable`). A class's slots are rows of
`chunk_vector_state` (under the Postgres authority, its Postgres table), or of
`memory_vector_state` for memory. The namespace-wide scope of documents keeps the bare
names the builds write (`method`, `build`, `reset`, `purge`, `purge_due`, `size`).
Memory keeps bare `method`, `reset`, `purge` and `purge_due` rows, which each scope reads
as [memory scopes](#memory-scopes) says; a bare memory `build` row is only one a build
below migration 454 wrote. Every other class or scope is `<kind>/<class>/<scope>`, and a
kind a class holds once is `<kind>/<class>`, such as the org's `upgrade/documents` row
under the namespace `''` ([below](#the-upgrade)). A scope can hold `/` (a branch name),
so a name is looked up whole; the status, which lists a namespace's scopes, cuts one only
after its kind and class, which hold none. The `vector_class` column (default
`documents`) lets a read filter one class.

`methods.method_for` resolves a scope's method from those rows: a scope with no row of
its own takes the namespace-wide row, a stored `default` is the class default with no
such fallback, a stored `brute_force` is the class's scan, and a method this release does
not serve for the class, or a word it does not know, is served as the scan. A `method`
row whose detail is `{"source": "upgrade"}` is the upgrade's, and its scope's source is
`upgrade`; every other writer's detail is `{}`, an override. `hnsw` serves
once its `build` row is `ready` (for memory's `private` and `shared` scopes, the
scope's own `build/memory/<scope>` row), `ivf` serves as one cluster until its `generation` row
names a generation, and an unreadable state serves the scan. A writer of a
slot of another class or scope, or of a method other than `hnsw` and `brute_force`,
waits until every live process runs the migration that adds `vector_class`
(`METHOD_SLOTS_MIGRATION`, [rolling upgrades rule 480](rolling-upgrades.md#the-rules)).

### Memory scopes

Each of memory's `private` and `shared` scopes holds a `method` row of its own
(`method/memory/private`, `method/memory/shared`) and is a build unit of its own
(`MEMORY_INDEX.scopes`). Its index rows are its partitions of the graph table
`memory_vectors`, and its build fills, checks, moves in, turns off and drops them
alone, under its own `build/memory/<scope>` row. A scope builds and serves a graph when
its own `method` row says `hnsw`, or, with no row of its own, when the namespace-wide
memory `method` row does: a namespace-wide row written before stays the override of a
scope without one, for its search and for its build. No set writes the namespace-wide
memory rows, and no build reads the namespace-wide `build` row. A scope whose method is
not `hnsw` holds no graph, and its partitions are dropped while the other scope's graph
serves. A dry run prices a scope's graph by that scope's rows, and the budget weighs it
beside the graph the scope already holds ([setting a method](#setting-a-method)).

A scope builds again from an empty partition after the newer of its own
`reset/memory/<scope>` row, which a set of `hnsw` on it writes, and the namespace-wide
`reset`, which an audit, an erasure or a restore writes for both scopes. The
namespace's `purge` and `purge_due` rows apply to both scopes.

A build below migration 454 builds a namespace's graph whole, under the namespace-wide
`build` row, which a scope's build does not read. So 454 is the memory index's migration
and its staging gate (`SCOPE_BUILD_MIGRATION`): while a process below it is live, no
scope's build begins or moves on, and no scope is turned off or swept, since a scope's
build would take the older build's partitions for leftovers of its own and drop them; a
memory set that queues a graph waits for it too ([rolling upgrades rule
906](rolling-upgrades.md#the-rules)). Meanwhile a write copies the rows of an `hnsw`
scope with no `build` row of its own into the graph the older build serves for it, by
the namespace-wide `build` row, and the budget counts that graph and that build. Once
none is live, each scope whose method is `hnsw` builds its own graph from an empty
partition, and its searches scan until that graph is ready. A scope does not take the
namespace-wide `build` row for its own: that row's walk cursor, counts and graph figures
cover both scopes' partitions, so it vouches for neither scope alone, and two scopes
reading it would count one graph twice in the budget. The build's hourly sweep deletes
that row, whose cursor is a copy of a source key.

The `chunks` scope is the namespace's memory chunks in `memory_chunks`. Its `configured`
is the first of `hnsw`, `ivf`, `codes_first` and `exact` that either memory scope is
configured with, its `source` that scope's (`private`'s where both are), and it serves
its table's scan, with `reason` `follows_memory_scopes` on every row.

## The status

`knowledge.vector_search_status` (a namespace viewer) answers one block per class, in the
order of the table above, each with its `default`, `exact_tables` (the tables a
`codes_first` default reads exactly), the embedding model and width its search embeds
with, `vector_copy` (the documents class's coded copy, [the coded
copy](../features/document-vector-search.md#the-coded-copy)) and `scopes`. A class lists
its scopes only where the namespace holds its vectors (one `LIMIT 1` read per table, on
the `(org, namespace)` key prefix) or a `method` or `build` row of it; the whole-namespace
scope comes first, and memory lists `private`, `shared` and `chunks`, in that order, and
no other. No class holds a request trace, a table whose rows record only that a
call ran, such as the latency readings on `events`: how long a call took lists no scope
(`tests/unit/test_vector_classes.py`). While the existence read fails, every class lists
its scopes. A call that names a class in `vector_class` answers that class alone, with its
scopes whatever the namespace holds. Beside the classes it answers `can_change_defaults`
(the caller is a platform admin) and, for a namespace admin, `org_budget`: the loaded
bytes of the org's graphs over its share of the memory budget (`memory_share`, null with
the budget at `0`). An `ivf` router is not counted there, nor in the budget a change is
weighed against.

A scope answers `configured` (its method, or the class default) and `source` (`default`,
`override` or `upgrade`), `serving` (what a search reads now) and `phase` (`ready`,
`queued`, `building`, `verifying`, `held`, `failed`, `backfilling`, `clustering`,
`warming` or `below_minimum`), with `progress` a whole percent where something is under
way. Where `serving` is not `configured`, `reason` is one word and `detail` one sentence,
which name methods in words (`compressed scan`, `HNSW`), never by id. Then its figures:
`recall`, `rows`, `indexed_rows`, `dead_share`, `parts`, `partitions`, `memory_bytes`
with `memory_counted_by`, `storage_bytes`, `budget_limit`, `built_at`, `verified_at`, and
for clusters `clusters`, `generation`, `fresh_rows`, `recentre_due` and the `ivf` block
(the cap on the clusters, probes, codes multiplier, strict recall, and the band of the
coded copy). `refused` holds, for an admin, the sentence each method would be refused
with now (`ivf` also while the namespace's state cannot be read), and `warnings` the
facts worth reading in one sentence each.

A viewer's status keeps, on every scope, the method, phase, source, reason, detail,
progress, recall and warnings, and on documents' whole-namespace scope also its rows,
indexed rows, dead share, loaded and stored bytes and its clusters with their `ivf`
block, which the namespace's readers count already. Every other field is at its empty
value, the band of the coded copy included: a field added to the model is hidden from a
viewer until the redaction names it (`rules.VIEWER_FIELDS`). An agent scope reads as
`agent#1`, `agent#2`, ..., numbered in the order of a keyed hash of the agent id, so no
viewer reads an agent id or orders them. A caller whose admin check could not be
verified reads the viewer's status.

## Setting a method

`knowledge.vector_search_set` (a namespace admin) takes `vector_class` (default
`documents`), `scope` (default `''`), `method` and `dry_run`. It refuses, in this order,
and writes nothing on a refusal:

| Status | `reason`                                | When                                                                                                                                                                                                                                                                                                                                         |
| ------ | --------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 422    | `invalid_scope`                         | the scope is not one of the class's                                                                                                                                                                                                                                                                                                          |
| 422    | `scope_not_settable`                    | the scope is memory's `chunks`, which follows the `private` and `shared` scopes                                                                                                                                                                                                                                                              |
| 422    | `method_unavailable`                    | the class does not serve the method                                                                                                                                                                                                                                                                                                          |
| 409    | `not_eligible`                          | the row would name `hnsw` or `ivf` and the namespace cannot take it now: for both, the namespace is an access mirror or a code store, or the memory budget cannot be read; for `hnsw` also, a ClickHouse replica runs a release Loom does not or its release cannot be read; for `ivf` also, the namespace's graph is still in place (below) |
| 422    | `budget_exceeded`, `org_share_exceeded` | the change queues a graph or router whose loaded bytes pass the memory budget, or the org's share of it; one of no bytes passes a budget of `0` alone, where the sentence says indexes are switched off                                                                                                                                      |
| 503    | `rollout_incomplete`                    | a live process runs below the migration the slots need, or for a write that queues a graph, below its index's migration: for memory, the one from which each scope builds apart (a write only)                                                                                                                                               |

A budget sentence names the setting and the change's own need, never another org's
graphs. A dry run (`dry_run: true`) takes the same refusals and writes nothing; it
answers the status of the asked class alone and `dry_run`, what the change would cost:
the partitions and parts it adds and the parts the index table would then hold of
`vector_index_part_budget`, the loaded and stored bytes, the build, rebuild and cold-load
times, the dead-row rebuild cadence (the plane's rule: a graph is built again once a
share of its rows is dead, for documents also once a dead row is 7 days old, at the
scope's rate of rows written in the last 7 days), the search time of the nearest
benchmark row where one is published, the org's share of its allowance and, for a
platform admin alone, the deployment's share of the budget, the clusters of an `ivf`
build, and `warnings`, each with the setting that bounds it. A share past 80% of its
bound warns; a graph below `knowledge_vector_index_min_chunks` warns and is not refused.
A graph of a namespace whose chunks expire warns `index_rows_expire`: its rows expire
with their chunks, and a row still there twice `merge_with_ttl_timeout` past its expiry
starts a rebuild at the next hourly audit.

A memory graph's figures are those of the rows its scope's build copies: a value row
for each servable head of the scope, and a key row beside each whose key vector has the
build's width.

A write runs `methods.plan`, which reads the scope's rows now with sequential
consistency, so a row another replica wrote a moment ago is in them, then
`methods.switch`:

1. When the method changes, a failed build is asked again, or the row newly names `hnsw`
   or `ivf`, it writes the scope's `build` row `queued` with the method and what serves
   meanwhile. A build reads the `method` row as written, so this row comes first: no pass
   finds the new method beside a `ready` row an earlier build left, which vouches for
   none of the rows written while the method was another. A graph of the documents
   whole-namespace scope writes a `reset` before it: a pass that read the graph `ready`
   before the change may still write `ready` over the queued row, and that row then
   names an older reset, so the next pass builds again ([the
   stamp](clickhouse.md#vector-storage)).
2. When the stored value changes, or the row is the upgrade's, it writes the `method`
   row: the method, or `default`. Setting the method the upgrade's row holds makes it
   the admin's, with no build.

A memory scope's set writes that scope's rows alone: a queued `hnsw` writes its
`reset/memory/<scope>` row first, for the same reason as the documents scope's reset,
then its queued `build/memory/<scope>` row, and the set then writes its `method` row
([memory scopes](#memory-scopes)). A scope with no `method` row of its own whose build
already reads `hnsw` through the namespace-wide row queues no build when it is set to
`hnsw`: the graph its build keeps vouches for those rows.

Setting the method a scope holds writes nothing and answers `changed: false`. The
process drops its cached state of the org once a write was attempted, a failed one
included, and the answer is the status after the call, read with sequential
consistency. A cleared override is never refused and weighs nothing: no build reads the
word `default` as a graph or clusters yet. Where the class default is `hnsw` or `ivf`,
such a scope is read by a scan of its vectors and a graph it held is dropped, while its
status names the class default as `configured` with phase `queued`; its dry run states
the scan's costs with the warning `default_not_built`, and its status the reason of that
name and the scan as `serving`, with no `built_at`, `verified_at`, `recall`,
`generation` or `clusters` from a graph or clusters the state rows describe, which no
search reads.

The graph of the documents whole-namespace scope lives in that scope's partitions of
`chunk_vectors`, which the index build drops when the method row turns to a scan or
`default` (it writes the `build` row `off`). An `ivf` build owns the same `build` row and
drops nothing, so a set refuses `ivf` while a graph may be in place
(`domain.graph_in_place`: a `method` row other than `ivf` and a `build` row that is not
`off`). A namespace moves from `hnsw` to `ivf` through a scan, once the build has
dropped the graph. No `ivf` namespace then holds index rows, and an erasure's reset
after a write that raced it drops the namespace's partitions at once
(`domain.drop_to_come` is false for `ivf`).

## The upgrade

A document namespace with no `method` row follows the class default, `hnsw`, while one
that held chunks before the staging tables' migration
(`DOCUMENT_INDEX.staging_migration`) was searched by a scan. Each pass of the index
worker first runs `vector_index_upgrade`, which waits until every live process runs that
migration (`machines.fleet_at`) and the migration ledger holds its row. The cutoff is the
ledger's first `applied_at` of the file. For each org that holds a chunk and no
`upgrade/documents` row, and takes work, it reads the namespaces with a chunk written
before the cutoff, mirrors, code stores and derived shadows left out, and writes each one
that holds no `method` row a `codes_first` row with the detail `{"source": "upgrade"}`
(`state.write_unset_methods`: the statement reads the held rows itself, with sequential
consistency, so a set that landed first is kept). It queues no build: the index build
turns the namespace off once, as for any scan, with its index partitions dropped and an
`off` build row. Last it writes the org's
`upgrade/documents` row with `kept`, the namespaces kept, and `past_min`, those of them
holding at least `knowledge_vector_index_min_chunks` live chunks, and for an org that
kept any, the audit row `vector_index.upgrade_kept` with those counts. A turn that
stopped before the marker runs again and counts the rows it wrote. No memory row is
written.

A pass works through the orgs for 25 seconds and leaves the rest to the next. Once no
org lacks the marker, the process reads them again an audit period later, so an org
created since gets its marker with `kept` `0`. The status warns `kept_by_upgrade` on a
namespace the upgrade kept that holds the minimum's chunks, while the class default is
`hnsw` or `ivf` ([the feature page](../features/document-vector-search.md#namespaces-the-upgrade-kept-on-their-scan)).
