# Document vector search method

The vector leg of [`knowledge.search`](knowledge.md#searching) ranks a namespace's
chunks by one of four methods, and an administrator of the namespace chooses which:

| Method        | What it does                                                                                                   | Recall      | Cost                                                                               |
| ------------- | -------------------------------------------------------------------------------------------------------------- | ----------- | ---------------------------------------------------------------------------------- |
| `exact`       | Exact scan: compares the query with every chunk of the namespace at full precision.                            | highest     | time grows with the namespace; no storage beyond the documents                     |
| `codes_first` | Compressed scan: scans the compressed codes of every chunk, then ranks the best candidates at full precision.  | near exact  | time grows with the namespace, at a fraction of the exact scan's reads             |
| `hnsw`        | Graph index (HNSW): takes candidates from a graph index, then ranks them by their distance to the query.       | approximate | stores the vectors a second time, uses ClickHouse memory and takes time to build   |
| `ivf`         | Clusters (IVF): reads the clusters of the coded copy nearest the query, codes first, and ranks the candidates. | approximate | a router of centroids in memory; the copy is clustered once the namespace is large |

`brute_force` names the scan (`codes_first`, or `exact` without the codec) and `default`
clears the namespace's choice, so it follows the class default. A namespace that never
set a method follows the documents default, by the scan where that is `hnsw` or `ivf`.
`hnsw` is faster on a large namespace and can miss a near chunk the scan finds. A
filtered search reads the index only when its filters keep enough of the namespace's
rows, and a request that sends `brute_force: true` is ranked by the exact scan under any
method ([how the vector leg was ranked](knowledge.md#how-the-vector-leg-was-ranked)).

The operations are
[`knowledge.vector_search_status`](../reference/operations/knowledge.md#knowledgevector_search_status),
for a viewer of the namespace, and
[`knowledge.vector_search_set`](../reference/operations/knowledge.md#knowledgevector_search_set),
for an administrator of it. Both are experimental. They cover every vector class of a
namespace ([vector index methods](../architecture/vector-index-methods.md)); this page is
about documents. In the dashboard, the namespace's **Settings** dialog reads and sets the
method in its [**Document vector search** block](dashboard.md#the-pages): a pick sends a
dry run and shows what the change costs, Confirm applies it and Cancel changes nothing.

## When to choose `hnsw`

Stay on a scan unless all of these hold: the namespace holds more chunks than
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`; its documents change rarely; most searches
carry no tag, date, class, format or source filter; the vector index memory budget
holds the graph and the disk holds the vectors twice. A namespace whose documents are
rewritten often is not a place for the index: each rewrite leaves a dead row, and the
index is built again from nothing when they pass 20% of it.

## Read the status

`knowledge.vector_search_status` answers each vector class with its default and, for a
class the namespace holds, each scope's method, state and figures.
`loom knowledge vector-search status` prints the same, a block per class that holds a
scope (`--class` prints one class whatever it holds):

```bash
loom knowledge vector-search status --namespace docs
```

```text
documents (default hnsw)
  Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows) since 2026-12-01T10:00Z
  whole namespace: configured hnsw; serving codes_first; building 61%
    The graph is being built; compressed scan serves until it passes its recall check.
    2,939,445 rows; 1,790,210 indexed; loaded 1.4 GiB (block model); 14 parts
memory (default codes_first)
  whole namespace: configured codes_first; serving codes_first; ready
Other class defaults: code codes_first, conversations codes_first, entities codes_first, tracker codes_first, other codes_first.
Organization budget use: memory 42%
```

The documents whole-namespace scope answers:

| Field                                | Holds                                                                                                                                                                                                |
| ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `configured`, `source`               | The method set (`override`), or the class default (`default`).                                                                                                                                       |
| `serving`                            | What a search of the namespace that sets only its query reads now. The search's own plan decides it, for the rows that search asks its vector leg for, so the status and that search agree.          |
| `phase`, `progress`                  | `ready`, `queued`, `building`, `verifying`, `held`, `failed`, `backfilling`, `clustering`, `warming` or `below_minimum`, with a whole percent while a build runs.                                    |
| `reason`, `detail`                   | Why `serving` is not `configured`: a word from the table below and one sentence.                                                                                                                     |
| `rows`, `indexed_rows`               | The namespace's live chunks under the serving embedding model, and the rows the index holds.                                                                                                         |
| `dead_share`                         | The share of index rows whose chunk is no longer live. The index is built again when it passes 20%.                                                                                                  |
| `parts`, `partitions`                | The parts and partitions the index is in. ClickHouse's merges reduce the parts.                                                                                                                      |
| `recall`                             | The recall@10 the build measured on this namespace's own chunks against the exact ranking, before a search read the index.                                                                           |
| `built_at`, `verified_at`            | When the index first was ready, and when the index build last verified it. A search reads an index verified in the last ten minutes.                                                                 |
| `memory_bytes`, `memory_counted_by`  | The bytes its graphs take loaded in ClickHouse's vector index cache, as the build counted them for the memory budget (`observed`), or the allocator's block model of their parts (`block_capacity`). |
| `storage_bytes`                      | The index's bytes on disk.                                                                                                                                                                           |
| `budget_limit`                       | The setting that queues or holds the build (`reason` `queued` or `held`); empty otherwise.                                                                                                           |
| `clusters`, `generation`, `ivf`, ... | For a namespace read through clusters ([below](#namespaces-read-through-clusters)).                                                                                                                  |
| `refused`                            | For an admin: the sentence each method would be refused with now.                                                                                                                                    |
| `warnings`                           | Facts worth reading first, one sentence each.                                                                                                                                                        |

A viewer reads the method, the state, the sentences and the figures of the documents
whole-namespace scope; no viewer reads another scope's sizes, an agent's id, the
refusals or the deployment's state. Every build checks its recall on the namespace's own
chunks and does not serve below the floor.

| `reason`              | A search that sets only its query is ranked by a scan because                                                                                                                                                                                                                                                                                                                                                                                                    |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `default_not_built`   | the method is the class default, which no build reads: the phase is `queued`, and a set of `hnsw` or `ivf` begins the build                                                                                                                                                                                                                                                                                                                                      |
| `not_built`           | no build has begun: the build has not started                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `building`            | the index is being built, or built again after a change of the embedding model or a worn index                                                                                                                                                                                                                                                                                                                                                                   |
| `merging`             | the index is in too many parts, or holds rows outside a graph; ClickHouse's merges fix both                                                                                                                                                                                                                                                                                                                                                                      |
| `page_size`           | the deployment's default reranker takes a head of 42 hits or more (`LOOM_KNOWLEDGE_SEARCH_RERANK_TOP`), which asks for more candidates than an index read returns                                                                                                                                                                                                                                                                                                |
| `filtered`            | a source assigned to the namespace has not been verified within the withhold bound (`LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_WITHHOLD_SECONDS`), the namespace's sources could not be read, or a source set to withhold is past its deletion bound ([document sources](../architecture/document-sources.md#a-source-past-its-deletion-bound)), so the search leaves those documents out and scans the namespace; or the caller's reads leave rows of the namespace out |
| `unverified`          | nothing vouched for the index in the last ten minutes                                                                                                                                                                                                                                                                                                                                                                                                            |
| `erasure`             | an erasure reset the index, which is built again from an empty partition                                                                                                                                                                                                                                                                                                                                                                                         |
| `fleet_upgrading`     | a server below this release is still live, so no index is verified until it is gone                                                                                                                                                                                                                                                                                                                                                                              |
| `recall_check_failed` | the build measured recall below the floor on the namespace's own chunks and does not serve                                                                                                                                                                                                                                                                                                                                                                       |
| `queued`              | the build waits for a free build slot (`budget_limit` names the bound); it starts on its own, oldest first                                                                                                                                                                                                                                                                                                                                                       |
| `held`                | the build filled its index, and its graphs would pass the memory budget or the org's share of it, or fit and its recall check waits for a build slot (`budget_limit` names which); each pass checks again                                                                                                                                                                                                                                                        |
| `disabled`            | every index is turned off for the deployment: `vector_index_memory_budget_bytes` is `0`                                                                                                                                                                                                                                                                                                                                                                          |

The caller's reads can be the only cause of `filtered`: a namespace whose rows the
caller's label scope leaves out ([reading labelled rows](../architecture/labels.md#reading-labelled-rows))
is scanned and reported `filtered` in an org with no withheld source, for a search that
sets no filter.

## Set the method

```bash
loom knowledge vector-search set hnsw --namespace docs           # dry run: prints what it costs
loom knowledge vector-search set hnsw --namespace docs --apply
```

```python
out = await agent.client.knowledge.vector_search_set({"namespace": "docs", "method": "hnsw"})
```

```bash
curl -s localhost:7777/v1/knowledge.vector_search_set -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'content-type: application/json' \
  -d '{"org": "acme", "namespace": "docs", "method": "hnsw", "dry_run": true}'
```

The command sends a dry run first and changes nothing without `--apply`; `dry_run: true`
does the same over the API. A dry run answers what the change would cost: the parts the
index table would hold of `LOOM_VECTOR_INDEX_PART_BUDGET`, the loaded and stored bytes,
the build, rebuild and cold-load times, how often the graph is built again for its dead
rows at the namespace's write rate, the org's share of loaded memory, and warnings, each
naming the setting that bounds it (a namespace below
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` among them):

```text
Dry run: nothing changed. documents whole namespace: hnsw.
Partitions: 1; parts: 1; the index table will hold 1,840 of 2,500
Loaded memory: 1.4 GiB; storage: 20.0 GiB
Build: 1 h; rebuild: 1 h; cold load: 8 s
Rebuilt for dead rows about every 7 days
Organization share of loaded memory: 42%
Pass --apply to set it.
```

With `--apply` the command sends the change only when the dry run's answer names no
field the server did not take (`--class` or `--scope` on a server a release behind), and
prints the scope's status line after it. Behind one load balancer the change can still
reach such a server after another answered the dry run: the command then says which
class's whole namespace the server applied the method to instead and exits 1. The answer
of a set carries the status after it, `dry_run` and `changed`. Setting the method the
namespace holds changes nothing, except `hnsw` on a `failed` build, which starts the
build again. The call is audited.

A set is refused, and writes nothing, with one sentence:

| Refused                                                                                                                                | Method          | Until                                                                                         |
| -------------------------------------------------------------------------------------------------------------------------------------- | --------------- | --------------------------------------------------------------------------------------------- |
| 409 `not_eligible`: a ClickHouse replica runs a release older than 26.8.66.20, the oldest Loom runs on, or its release is unread       | `hnsw`          | ClickHouse is upgraded                                                                        |
| 409 `not_eligible`: the namespace is an access mirror or a code store                                                                  | `hnsw`, `ivf`   | never: Loom keeps those for its own rows                                                      |
| 409 `not_eligible`: chunks expire by a retention on the deployment or the namespace                                                    | `hnsw`          | the retention is removed                                                                      |
| 409 `not_eligible`: the budget cannot be read: ClickHouse reports no vector index cache size                                           | `hnsw`, `ivf`   | it does                                                                                       |
| 409 `not_eligible`: the namespace may still hold a graph, which nothing drops once the method is `ivf`                                 | `ivf`           | a scan is set and the index build has dropped the graph, a few minutes later                  |
| 422 `budget_exceeded` or `org_share_exceeded`: the graph or router would pass the vector index memory budget, or the org's share of it | `hnsw`, `ivf`   | another namespace is set to a scan, or a platform admin raises the setting the sentence names |
| 422 `budget_exceeded`: every index is switched off for the deployment                                                                  | `hnsw`, `ivf`   | a platform admin unsets `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` or raises it                  |
| 503 `rollout_incomplete`: a server below this release is live                                                                          | any, on a write | the rolling upgrade is over and no such server is live                                        |

A fact that cannot be read refuses the methods of its row. A scan and `default` are
never refused by the deployment's state or the namespace's. A set whose build would wait
for a build slot is not refused: the build is `queued` and starts on its own.

After a set to `hnsw` the index build copies the namespace's chunks into a staging
table that no search reads, has ClickHouse merge them and build their graphs there,
checks their recall against the exact ranking, and only then moves the parts into the
index and verifies it. Searches are ranked by a scan until then, and the status answers
`building`. A build that falls short of the floor never serves: the index that served
before keeps serving for an hour from the build's start, the time between two audits,
and the scan after that or when no index served. After a set to a scan, searches stop
reading the index within about 30 seconds and the build drops the index's storage about
90 seconds later; the documents are untouched. A set to `default` is read the same way
while the documents default is `hnsw` or `ivf`: no graph or clusters are built yet for a
namespace that follows the class default, and its dry run and its status say so
(`default_not_built`). A namespace moves from `hnsw` to `ivf` through a scan: `ivf` is
refused while a graph may be in place, since nothing drops it once the method is `ivf`.
[The index build](../architecture/clickhouse.md#the-index-row-is-written-first) has the
statements.

## The vector index memory budget

Every graph of the deployment, the document index's and the memory index's alike,
counts against one budget: `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` of each ClickHouse
replica's vector index cache, or 80% of `vector_similarity_index_cache_size` while it
is unset. A graph counts at its loaded bytes: the cache's growth the build measured
when it first loaded the graph, kept while it lies within 0.8 to 1.25 times the model
and the parts do not change, or else the block model of the graph library's allocator,
from each part's rows, the vector width, the quantization and the connectivity. The
bytes a part holds on disk are not used: a loaded graph is larger, by a factor that
changes with its size.

A set that queues a graph is refused (422) while the graph would pass the budget, or
`LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX` of it for the org, and the sentence names the
setting and the graph's own need, and no other namespace. Graphs grow as a namespace
does, so the build checks again once it has filled the index: past the budget or the
share it writes `held` and drops nothing. Writes keep copying into the held index,
searches scan, or read the index a rebuild replaces for an hour from the build's start,
and each pass checks again, so the build goes on once there is room and a build slot is
free; while its graphs fit and no slot is free, its row names the bound in
flight. An index that has been ready keeps its room and keeps serving when its graphs
grow past the budget; `loom.vector_index.budget_used_bytes` then passes
`loom.vector_index.budget_bytes`, and new builds are held until there is room. Each
index's pass weighs its builds against the other index's graphs as it read them when it
began, so the document and memory passes, which run apart, can together pass the budget
by the graphs one calls ready while the other runs; their next passes hold every new
build until there is room.

At most `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT` builds of an index that has never been
ready run at once, and at most `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG` of them
for one org, as each index's pass counts them when it begins: the document and the
memory index's passes run apart, so each can take the last slot. The others wait
`queued`, and the oldest takes the next free slot. A rebuild of an index whose storage
holds copies of rows (a ready, held or failed index), after an erasure, a purge or a
worn index, takes no slot and is never queued: the copies of purged rows leave within
an audit period. The build's fill statements run at the `background` traffic class's
priority, below every read a request makes.

## Vector classes and their default method

Every vector column Loom stores belongs to one of seven vector classes: `documents`
(document chunks), `memory`, `code`, `conversations`, `entities`, `tracker` and
`other` ([vector index methods](../architecture/vector-index-methods.md#vector-classes)
has the columns of each). Each class has a default method, a platform setting, and the
status reports each class's block with its `default` and `exact_tables`:

| Method        | What it does                                                                                                                                                   |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `exact`       | A full-precision scan.                                                                                                                                         |
| `codes_first` | A scan of the column's Quantized codes, rescored at full precision. A table whose vector column carries no codec is read exactly, and `exact_tables` names it. |
| `hnsw`        | A graph index. Documents and memory.                                                                                                                           |
| `ivf`         | A codes-first scan of the coded copy's clusters nearest the query. Documents only.                                                                             |

A document search reads the documents default: a namespace keeps the method its row
stores, a stored `brute_force` read as the class's scan (`codes_first` on a coded
column, else `exact`), and one with no row takes the default, `exact` and `codes_first`
each ranked by its own scan, from its coded copy once that is complete
([below](#searches-read-the-copy-once-it-is-complete)). An index or clusters are built
only for a namespace whose row stores `hnsw` or `ivf`, so one whose `hnsw` or `ivf` comes
from the default alone is ranked by the class's scan. A memory search ranks a scope with
no memory `method` row by the memory default, and so does a write's conflict check
candidate read: `exact` keeps the fact statement off the codes, and `hnsw` is ranked by
the scan, since a graph is built only for a namespace whose memory `method` row says
`hnsw`
([vector methods of memory scopes](../architecture/memory-architecture.md#vector-methods-of-memory-scopes)).
No search reads the other defaults. A default is changed
by a platform administrator (`/v1/admin/settings.set`; an org admin is refused with a
sentence that names it a platform setting), and a method this release does not serve for
the class is refused.

A namespace whose stored method is `ivf` is read through its clusters
([below](#namespaces-read-through-clusters)). A later release can store a method this
one does not serve, or a method for another class or for a part of a namespace. This
release ranks a namespace whose stored method it does not serve by the class's scan, so
while a fleet runs both releases a search returns the same rows from either. A set to
`brute_force` over such a stored method writes the class's scan. The documents
default `ivf` is refused while a server below this release is live.

## The coded copy

Each document chunk that carries a vector also has a row in `loom.chunk_ivf`, a narrow
copy of its vector under the Quantized codec, beside its key, identity, labels and hidden
flag. A namespace whose method is `ivf` is read through this copy instead of
`loom.chunks`. A write stores the copy row first, and a write whose copy row cannot be
stored stores nothing and answers a retryable 503 (`BACKEND_UNAVAILABLE`). The copy is
written once every server of the deployment runs the migration that adds it, and deletes,
purges, erasure and the chunks' retention remove its rows with their chunks
([the coded copy](../architecture/clickhouse.md#the-coded-copy-of-document-vectors)).

## Searches read the copy once it is complete

The rows written before the copy existed are copied by a back-fill that the
`knowledge_vector_index` worker runs after its index and cluster builds, once every
server of every deployment runs the release that adds the back-fill. It copies the most
searched namespaces of the last week first, then the largest, one namespace for each
build slot the index and cluster builds leave free (`LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT`,
`LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG`); a copy holds its slot until it is ready.
A namespace whose method row says `hnsw`, with at least
`LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS` live chunks, trains centroids on a sample of its
chunks first, so each vector is copied once, into its cluster, and its clusters serve
once their recall check passes. A namespace with no method row is copied as one cluster.
A namespace whose method is `ivf` is copied by its own build.

Once a namespace's copy is complete, a search that ranks it by a scan (its method or the
documents default is `exact` or `codes_first`, the default is `hnsw` or `ivf` and the
namespace has no method row, or its `hnsw` index is not built) scores its vectors in the
copy, codes first, or at full precision where its scan is `exact`, and reads only the
hits' rows from `loom.chunks`; `vector_methods` still names the namespace `brute_force`,
and `coverage.legs[].vector` names the copy's scan. The copies one search reads this way
hold no more rows together than `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`, the rows a
clustered read's probes are cut to under the same time limit, taken in the order the
request names the namespaces; the scan ranks the rest. A copy's rows are counted when it
becomes complete and again at its hourly check. A search ranks by the scan instead when
it has a filter other than the one that keeps the shared documents, reads at a past time,
asks for hidden chunks or for brute force, or asks for a page past the candidate bound,
and so does a namespace with a withheld source. The scan of namespaces whose copies are
all complete ranks their copy rows too, codes first or at full precision as the scan
reads, under the request's filters, and reads only the hits' rows from `loom.chunks`
([reads of a chunk's vector](../architecture/clickhouse.md#reads-of-a-chunks-vector));
it scans `loom.chunks` when a namespace's copy is incomplete, and for the readable
derived shadows, which have no copy. The read of the copy applies the caller's label
scope before it ranks, so a namespace whose rows the caller may not read is still scored
in its copy. A search whose read of the copy fails or comes back short scans the
namespace's chunks instead, and so does each search of it in the next 30 seconds; each
names it in `vector_index_skipped` with `failed`. A search reads a copy in place of the
chunks only once every server runs the release that adds the back-fill. An embedding
rebuild empties every copy: it marks each copy incomplete first and waits out the
searches that still read it as complete, about 30 seconds, before it publishes the
emptied copies.

The documents class's `vector_copy` block holds the copy's `state` (`waiting` until every server
runs the release that adds the back-fill, `queued`, `backfilling` or `ready`), `copied`
rows (an upper bound, never shown past `total`) and `total` rows, `progress` (whole
percent, rounded down, and 100 only once ready), `started_at`, `ready_at`, and `reason`
`copy_rows_missing` when the hourly check of a ready copy found a chunk row with no copy
row and the copy is being filled again. The command and the dashboard print the same
figure:

```text
Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows) since 2026-12-01T10:00:00Z
```

## Namespaces read through clusters

A namespace whose method row says `ivf` is read through its coded copy, which the
`knowledge_vector_index` worker completes and clusters:

- Below `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS` stored chunks with a vector, the
  chunks of a retired ingestion among them as the copy holds them, a search scans the
  whole copy, codes first, as one cluster. An hourly look starts the
  clustering once the namespace has grown past it.
- Past it, the build trains centroids on a sample of the namespace's vectors (one
  cluster for each `LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS` rows, at most 32,768), moves
  every copy row into its nearest cluster, and checks recall@10 of the clustered read
  against an exact scan of the copy on the namespace's own vectors. Below 0.95 it raises
  the codes multiplier, then the probes; when neither can rise the build is `failed`
  (`recall_check_failed`, alert `LoomVectorBuildFailed`) and searches read the clusters
  the namespace served before, or the copy as one cluster when it served none, until
  the build begins again, a day later, on a new sample.
- A search reads the clusters nearest the query
  (`max(LOOM_VECTOR_IVF_PROBES, the build's probes)`), the clusters the build emptied,
  and the fresh tier of rows written since. Probes whose rows would pass the threshold
  are cut, and the answer's `applied` names the cut: `field` `probes`, the probes asked
  for and read, and `setting` `vector_method_threshold_documents`. A read that fails,
  or passes the 1 s limit of an index read, is answered by the scan, and the leg says
  `brute_force` for the namespace.

The documents whole-namespace scope of such a namespace answers the serving
`generation` (0 while the copy is read as one cluster), `clusters`, `fresh_rows` (the
last hourly count taken since the generation was served, or the count at its serve
before the first one), `recentre_due` (a split under way, a cluster past twice the
target rows, a generation below the serving one not deleted yet, or a cluster a purge
took rows from not re-centred yet) and `recall` as the check of the serving generation,
or of a build under way or failed, measured it (null while a ready build serves no
generation), with `phase`, and a `reason` and its `detail` sentence when the copy is
read as one cluster (`one_cluster`), when the build failed (`recall_check_failed`, or
`deletes_unapplied` after ClickHouse left the deletes of the rows it moved unapplied
for an hour), saying what searches read meanwhile, or while it waits for ClickHouse to
apply those deletes (`deletes_pending`). Its `ivf` block adds `clusters_capped_by`
(`router` or `sample_memory` when the clusters are fewer than the rows ask for),
`probes`, `codes_multiplier`, `checked_recall_strict` (ties not counted) and, for an
admin, the band of the coded copy's partitions the namespace shares. The command prints
the clusters on the scope's line, and under it one line of what they hold, with `upkeep
due` while `recentre_due` holds; the dashboard shows that line in the same words:

```text
  whole namespace: configured ivf; serving ivf, 240 clusters; ready
    ivf: generation 3, 240 clusters, probes 64, multiplier 50, recall 0.981 (strict 0.975), fresh tier 1,200 rows
```

An hourly pass moves the rows of no cluster into their nearest one once they reach
`LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS`, and splits a cluster past twice that in two, with
no read missing a row meanwhile. An erasure moves each cluster an erased row was in to
the mean of the rows left before it deletes them, and the other clusters keep theirs. A
purge of document versions, or a write's delete of its own chunks, records the clusters
it takes rows from, which the next erasure or hourly pass re-centres, so no centroid
keeps an erased vector. An erasure also deletes the centroids the copy back-fill trained
and no search uses yet for any other namespace it touched, whose copy is then read as
one cluster; an erasure of a namespace deletes its centroids
([clusters of the coded copy](../architecture/clickhouse.md#clusters-of-the-coded-copy)).

## Warm and cold reads

The documents leg of a `knowledge.search` or `search.query` answer names how its vector
reads ran in `coverage.legs[].tier`: `cold` when one of the statements that ranked it took
`LOOM_VECTOR_COLD_READ_MS` (150) or more of ClickHouse's time, `warm` when none did. The
field is absent when the search ran no vector read, as in `search_mode: "lexical"`. A read
whose vectors are not in the page cache or the vector index cache reads them from disk,
and a warm read of a large scan can take as long; set the setting above the warm reads'
slowest time on your largest namespaces.

```json
{ "leg": "knowledge", "state": "searched", "hits": 10, "tier": "warm" }
```

Every vector-ranked read sends `merge_tree_min_rows_for_concurrent_read` from
`LOOM_VECTOR_SCAN_CONCURRENT_READ_MIN_ROWS` (1024), so a scan of a namespace or a scope
smaller than ClickHouse's default of 163,840 rows reads on several threads. It returns
the same rows, except among rows tied on distance at its cut, where the split between the
threads decides which it keeps ([where there is a vector
index](../architecture/clickhouse.md#where-there-is-a-vector-index-and-why-not-elsewhere)).

## Settings

All are live settings ([configuration](../reference/configuration.md)).

| Setting                                      | Default       | Meaning                                                                                                                                                                                        |
| -------------------------------------------- | ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES`      | unset         | The bytes of each replica's vector index cache every graph may take, counted as loaded. Unset: 80% of the cache. `0` turns every index off.                                                    |
| `LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX`     | `1.0`         | The share of the budget one org's graphs may take; past it only that org's builds are held.                                                                                                    |
| `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT`         | `2`           | Builds of an index that has never been ready running at once in the deployment; the others wait `queued`.                                                                                      |
| `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG` | `1`           | Of those, builds of one org at once.                                                                                                                                                           |
| `LOOM_VECTOR_INDEX_PART_BUDGET`              | `2500`        | The active parts one index table may take (four times this for a managed ClickHouse service as a whole). A clustered namespace takes 8 partitions of the coded copy of its own only within it. |
| `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`     | `200000`      | The live chunks from which a graph pays off; a dry run of `hnsw` below it warns.                                                                                                               |
| `LOOM_VECTOR_METHOD_DEFAULT_DOCUMENTS`       | `hnsw`        | The default method of the documents class: `exact`, `codes_first`, `hnsw` or `ivf`.                                                                                                            |
| `LOOM_VECTOR_METHOD_DEFAULT_MEMORY`          | `codes_first` | The default method of the memory class: `exact`, `codes_first` or `hnsw`.                                                                                                                      |
| `LOOM_VECTOR_METHOD_DEFAULT_<CLASS>`         | `codes_first` | The default method of each other class (`CODE`, `CONVERSATIONS`, `ENTITIES`, `TRACKER`, `OTHER`): `exact` or `codes_first`.                                                                    |
| `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`     | `2200000`     | The rows of one namespace past which its coded copy is clustered, the rows a clustered read's probes are cut to, and the most rows of the copies one search reads whole.                       |
| `LOOM_VECTOR_METHOD_THRESHOLD_<CLASS>`       | `1070000`     | The same for each other class. No read of this release uses them.                                                                                                                              |
| `LOOM_VECTOR_HNSW_EF_SEARCH`                 | `256`         | The graph's candidate list while a search reads it, at least the candidates the read asks for.                                                                                                 |
| `LOOM_VECTOR_HNSW_RESCORE_MULTIPLIER`        | `8.0`         | The candidates a graph or clustered read asks for per row of its page, at least 60, each rescored at full precision.                                                                           |
| `LOOM_VECTOR_FILTER_POSTFILTER_MIN_SHARE`    | `0.3`         | The share of a namespace's rows a search's filters, or the caller's label removals, must keep for the index to serve it.                                                                       |
| `LOOM_VECTOR_FILTER_FETCH_MULTIPLIER`        | `10.0`        | How many times its candidates a filtered index read asks for.                                                                                                                                  |
| `LOOM_VECTOR_INDEX_CANDIDATE_CEILING`        | `1000`        | The most candidates a graph read asks for; a search that needs more is ranked by the scan, and reads no clusters or coded copy either.                                                         |
| `LOOM_VECTOR_IVF_PROBES`                     | `64`          | Clusters a clustered read probes besides the fresh tier, unless its build's recall check raised them.                                                                                          |
| `LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS`        | `10000`       | The rows a cluster is trained to hold.                                                                                                                                                         |
| `LOOM_VECTOR_IVF_CODES_MULTIPLIER`           | `50`          | Codes a clustered read rescores, as a multiple of its candidates, unless its build's recall check raised it.                                                                                   |
| `LOOM_VECTOR_SCAN_CONCURRENT_READ_MIN_ROWS`  | `1024`        | Rows below which ClickHouse reads a range on one thread, sent on every vector-ranked read. `0` sends nothing, so ClickHouse's default applies.                                                 |
| `LOOM_VECTOR_COLD_READ_MS`                   | `150`         | Milliseconds of server time at which one statement of the vector leg makes the leg's `tier` `cold`.                                                                                            |

With the budget at `0`, no server writes an index row or reads an index, a set of
`hnsw` or `ivf` is refused (`budget_exceeded`, the sentence says indexes are switched
off), and the index builds drop every index's storage about 90 seconds after they
read the setting. The chosen methods stay: with the budget unset or above `0` again
each index is built from nothing. What ClickHouse must be given for the index is in
[deployment](../operations/deployment.md#document-vector-index).
