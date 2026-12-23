# Document vector search method

The vector leg of [`knowledge.search`](knowledge.md#searching) ranks a namespace's
chunks by one of two methods, and an administrator of the namespace chooses which:

| Method        | What it does                                                                                     | Recall      | Cost                                                                             |
| ------------- | ------------------------------------------------------------------------------------------------ | ----------- | -------------------------------------------------------------------------------- |
| `brute_force` | Brute force (full scan): compares the query with every chunk of the namespace.                   | highest     | time grows with the namespace; no storage beyond the documents                   |
| `hnsw`        | HNSW index: takes candidates from a graph index, then ranks them by their distance to the query. | approximate | stores the vectors a second time, uses ClickHouse memory and takes time to build |

`brute_force` is the default, and a namespace that never set a method uses it. `hnsw`
is faster on a large namespace and can miss a near chunk the scan finds. A filtered
search is ranked by brute force under either method, and so is a request that sends
`brute_force: true` ([how the vector leg was ranked](knowledge.md#how-the-vector-leg-was-ranked)).
No other method can be set: any other word is refused as an invalid value.

The operations are
[`knowledge.vector_search_status`](../reference/operations/knowledge.md#knowledgevector_search_status),
for a viewer of the namespace, and
[`knowledge.vector_search_set`](../reference/operations/knowledge.md#knowledgevector_search_set),
for an administrator of it. Both are experimental. In the dashboard, the namespace's
**Settings** dialog reads and sets the method in its
[**Document vector search** block](dashboard.md#the-pages).

## When to choose `hnsw`

Stay on brute force unless all of these hold: the namespace holds more chunks than
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`; its documents change rarely; most searches
carry no tag, date, class, format or source filter; the vector index memory budget
holds the graph and the disk holds the vectors twice. A namespace whose documents are
rewritten often is not a place for the index: each rewrite leaves a dead row, and the
index is built again from nothing when they pass 20% of it.

## Read the trade before choosing

`knowledge.vector_search_status` answers the method, the state of the index and what
an index of this namespace costs. `loom knowledge vector-search status` prints the
same:

```bash
loom knowledge vector-search status --namespace docs
```

```text
Method: brute_force (Brute force (full scan))
State: off
The benchmark has no row at this vector width. Each build checks recall on the namespace's own chunks before a search uses the index.
An HNSW index of this namespace's 1,200,000 chunks: about 7.5 GiB more storage, 1017.2 MiB of ClickHouse vector index memory, about 29 min to build.
hnsw may be set.
Class defaults: documents hnsw; memory codes_first; code codes_first (exact: code_chunks_prefix); conversations codes_first; entities codes_first; tracker codes_first; other codes_first (exact: events, query_nodes)
```

| Field               | Holds                                                                                                                                                                                                                                                                             |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `method`            | `brute_force` or `hnsw`: what `knowledge.vector_search_set` chose. A namespace whose method row says `ivf`, which that op does not write, answers `brute_force` and `state` `off`: its `ivf` block holds its method's state, and the command prints `Method: ivf` and that block. |
| `state`             | `off` (no index), `building` (a queued or held build among them), `ready` or `failed`.                                                                                                                                                                                            |
| `serving`           | Whether a search of the namespace that sets only its query reads the index now. The search's own plan decides it, for the rows that search asks its vector leg for, so the status and that search agree.                                                                          |
| `reason`, `detail`  | Why not, for a namespace whose method is `hnsw`: a word from the table below and one sentence.                                                                                                                                                                                    |
| `chunks_live`       | The namespace's live chunks under the serving embedding model.                                                                                                                                                                                                                    |
| `chunks_indexed`    | The rows the index holds.                                                                                                                                                                                                                                                         |
| `dead_share`        | The share of index rows whose chunk is no longer live. The index is built again when it passes 20%.                                                                                                                                                                               |
| `parts`             | The parts the index is in. ClickHouse's merges reduce them.                                                                                                                                                                                                                       |
| `checked_recall`    | The recall@10 the build measured on this namespace's own chunks against the exact ranking, before a search read the index.                                                                                                                                                        |
| `built_at`          | When the index first was ready.                                                                                                                                                                                                                                                   |
| `verified_at`       | When the index build last verified the index. A search reads an index verified in the last ten minutes.                                                                                                                                                                           |
| `index_bytes`       | The index's bytes on disk.                                                                                                                                                                                                                                                        |
| `memory_bytes`      | The bytes its graphs take loaded in ClickHouse's vector index cache, as the build counted them for the memory budget, or the block model of their parts before it has.                                                                                                            |
| `memory_counted_by` | How: `observed`, the cache's growth when the build loaded the graphs, or `block_capacity`, the allocator's block model of their parts.                                                                                                                                            |
| `budget_limit`      | The setting that queues or holds the build (`reason` `queued` or `held`); empty otherwise.                                                                                                                                                                                        |
| `estimate`          | For an index of `chunks_live` chunks: `storage_bytes`, `memory_bytes` and `build_seconds`.                                                                                                                                                                                        |
| `reference`         | The benchmark row nearest the namespace's size at the deployment's vector width: recall@10 and p95 of both methods for the default search. Null when it has no row.                                                                                                               |
| `eligible`          | Whether `hnsw` may be set now.                                                                                                                                                                                                                                                    |
| `refusal`           | The sentence a set to `hnsw` would be refused with; empty when `eligible`.                                                                                                                                                                                                        |
| `class_defaults`    | Every vector class with its default method ([vector classes](#vector-classes-and-their-default-method)).                                                                                                                                                                          |
| `ivf`               | For a namespace whose method row says `ivf`: its clusters ([below](#namespaces-read-through-clusters)); null otherwise.                                                                                                                                                           |

Recall is shown beside time: `reference` carries both methods' recall and both
methods' p95, on synthetic vectors, and the command prints them in one sentence. At a
vector width the benchmark has no row for, `reference` is null and the index is still
offered: every build checks its recall on the namespace's own chunks and does not
serve below the floor, and the status then answers the measured `checked_recall`.

The estimate is arithmetic on the live chunk count. The index table stores each vector
again at two bytes a dimension, and the graph holds it once more, at one bit a
dimension from 3,072 dimensions and one byte a dimension below, with about 200 bytes
of links on disk. In memory the estimate is the graph's loaded bytes, from the same
block model the memory budget counts by ([the memory
budget](#the-vector-index-memory-budget)). The link size, and the build rate of about
6,000 chunks a second copied and 770 a second built into a graph, were read from
`system.parts` and the statement times of 10,000 synthetic vectors merged into one
part. A build's time grows with the merges ClickHouse runs before the parts settle, so
`build_seconds` is a floor.

| `reason`              | A search that sets only its query is ranked by brute force because                                                                                                                                                                                                                                                                                                                                                                                               |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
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
loom knowledge vector-search set hnsw --namespace docs           # dry run: prints the trade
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

The command changes nothing without `--apply`, and `dry_run: true` does the same over
the API: both answer the status, with the estimate, the reference figures and the
refusal a real call would get. The answer of a set carries the status fields and
`changed`. Setting the method the namespace holds changes nothing, except `hnsw` on a
`failed` build, which starts the build again. The call is audited.

`hnsw` is refused, with `PRECONDITION_FAILED` (`reason: "not_eligible"`) and one
sentence, while the deployment cannot serve an index of the namespace:

| Refused while                                                                                                | Until                                                                                           |
| ------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------- |
| every index is turned off for the deployment                                                                 | an operator unsets `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` or raises it                         |
| a server below this release is live                                                                          | the rolling upgrade is over and no such server is live                                          |
| a ClickHouse replica runs a release older than 26.8.66.20, the oldest Loom runs on, or its release is unread | ClickHouse is upgraded                                                                          |
| the namespace is an access mirror or a code store                                                            | never: Loom keeps those for its own rows                                                        |
| the namespace has fewer live chunks than `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`                            | it grows; below the minimum the scan is as fast                                                 |
| chunks expire by a retention on the deployment or the namespace                                              | the retention is removed                                                                        |
| the graph would pass the vector index memory budget, or the org's share of it                                | another namespace is set to `brute_force`, or an operator raises the setting the sentence names |
| the budget cannot be read: ClickHouse reports no vector index cache size                                     | it does                                                                                         |

A fact that cannot be read refuses `hnsw`. `brute_force` is never refused. A set
whose build would wait for a build slot is not refused: the build is `queued` and
starts on its own.

After a set to `hnsw` the index build copies the namespace's chunks into the index,
lets ClickHouse merge them into graphs, checks recall and verifies the index. Searches
are ranked by brute force until then, and the status answers `building`. After a set
to `brute_force`, searches stop reading the index within about 30 seconds and the build
drops the index's storage about 90 seconds later; the documents are untouched.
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

A set to `hnsw` is refused while the graph would pass the budget, or
`LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX` of it for the org, and the sentence names
the setting and no other namespace. Graphs grow as a namespace does, so the build
checks again once it has filled the index: past the budget or the share it writes
`held` and drops nothing. Writes keep copying into the held index, searches scan, and
each pass checks again, so the build goes on once there is room and a build slot is
free; while its graphs fit and no slot is free, its row names the bound in flight. An
index that has been ready keeps its room and keeps serving when its graphs
grow past the budget; `loom.vector_index.budget_used_bytes` then passes
`loom.vector_index.budget_bytes`, and new builds are held until there is room. Each
index's pass weighs its builds against the other index's graphs as it read them when it
began, so the document and memory passes, which run apart, can together pass the
budget by the graphs one calls ready while the other runs; their next passes hold
every new build until there is room.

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
`other` ([vector classes](../architecture/clickhouse.md#vector-classes) has the columns
of each). Each class has a default method, a platform setting, and the status reports
them all under `class_defaults`, each as `vector_class`, `method` and `exact_tables`:

| Method        | What it does                                                                                                                                                   |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `exact`       | A full-precision scan.                                                                                                                                         |
| `codes_first` | A scan of the column's Quantized codes, rescored at full precision. A table whose vector column carries no codec is read exactly, and `exact_tables` names it. |
| `hnsw`        | A graph index. Documents only.                                                                                                                                 |
| `ivf`         | A codes-first scan of the coded copy's clusters nearest the query. Documents only.                                                                             |

The defaults are reported, and no search reads them: a namespace keeps the method its
row stores, and one with no row is ranked by brute force, from its coded copy once that
is complete ([below](#searches-read-the-copy-once-it-is-complete)). The memory default sets the
method of a write's conflict check candidate read in a namespace with no row. A default
is changed by a platform administrator (`/v1/admin/settings.set`), and a method this
release does not serve for the class is refused.

A namespace whose stored method is `ivf` is read through its clusters
([below](#namespaces-read-through-clusters)). A later release can store a method this
one does not serve, or a method for another class or for a part of a namespace. This
release ranks a namespace whose stored method is neither `hnsw` nor `ivf` by brute
force, so while a fleet runs both releases a search returns the same rows from either. A
set to `brute_force` over such a stored method writes `brute_force`. The documents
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

Once a namespace's copy is complete, a search that ranks it by brute force (no method
row, `brute_force`, or an `hnsw` index that is not built) scores its vectors in the
copy, codes first, and reads only the hits' rows from `loom.chunks`; the answer still
names the namespace `brute_force`. The copies one search reads this way hold no more
rows together than `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`, the rows a clustered read's
probes are cut to under the same time limit, taken in the order the request names the
namespaces; the rest are scanned from `loom.chunks`. A copy's rows are counted when it
becomes complete and again at its hourly check. A search scans `loom.chunks` instead
when it has a filter other than the one that keeps the shared documents, reads at a past
time, asks for hidden chunks or for brute force, or asks for a page past the candidate
bound, and so does a namespace with a withheld source. The read of the copy applies the
caller's label scope before it ranks, so a namespace whose rows the caller may not read
is still scored in its copy. A search whose read of the copy fails scans the namespace
too, and so does each search of it in the next 30 seconds; each names it in
`vector_index_skipped` with `failed`. A search reads a copy in place of the chunks only
once every server runs the release that adds the back-fill. An embedding rebuild empties
every copy: it marks each copy incomplete first and waits out the searches that still
read it as complete, about 30 seconds, before it publishes the emptied copies.

The status's `vector_copy` block holds the copy's `state` (`waiting` until every server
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

The status's `ivf` block holds the serving `generation` (0 while the copy is read as one
cluster), `clusters`, `clusters_capped_by` (`router` or `sample_memory` when the
clusters are fewer than the rows ask for), `probes`, `codes_multiplier`, `fresh_rows`
(the last hourly count taken since the generation was served, or the count at its serve
before the first one), `recentre_due` (a split under way, a cluster past
twice the target rows, a generation below the serving one not deleted yet, or a cluster
a purge took rows from not re-centred yet), `checked_recall` and `checked_recall_strict`
(ties not counted) as the check of the serving generation, or of a build under way or
failed, measured them (null while a ready build serves no generation), the build's
`phase` and a `detail` sentence when the copy is read as one cluster, when the build
failed, or while it waits for ClickHouse to apply the deletes of the rows it moved. The
command names the method `ivf` and prints the block on one line in place of the index's
state, with `upkeep due` while `recentre_due` holds:

```text
Method: ivf (Clusters of the coded copy)
ivf: generation 3, 240 clusters, probes 64, multiplier 50, recall 0.981 (strict 0.975), fresh tier 1,200 rows; build ready.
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
| `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`     | `200000`      | The live chunks a namespace needs before `hnsw` may be set.                                                                                                                                    |
| `LOOM_VECTOR_METHOD_DEFAULT_DOCUMENTS`       | `hnsw`        | The default method of the documents class: `exact`, `codes_first`, `hnsw` or `ivf`.                                                                                                            |
| `LOOM_VECTOR_METHOD_DEFAULT_<CLASS>`         | `codes_first` | The default method of each other class (`MEMORY`, `CODE`, `CONVERSATIONS`, `ENTITIES`, `TRACKER`, `OTHER`): `exact` or `codes_first`.                                                          |
| `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`     | `2200000`     | The rows of one namespace past which its coded copy is clustered, the rows a clustered read's probes are cut to, and the most rows of the copies one search reads whole.                       |
| `LOOM_VECTOR_METHOD_THRESHOLD_<CLASS>`       | `1070000`     | The same for each other class. No read of this release uses them.                                                                                                                              |
| `LOOM_VECTOR_IVF_PROBES`                     | `64`          | Clusters a clustered read probes besides the fresh tier, unless its build's recall check raised them.                                                                                          |
| `LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS`        | `10000`       | The rows a cluster is trained to hold.                                                                                                                                                         |
| `LOOM_VECTOR_IVF_CODES_MULTIPLIER`           | `50`          | Codes a clustered read rescores, as a multiple of its candidates, unless its build's recall check raised it.                                                                                   |
| `LOOM_VECTOR_SCAN_CONCURRENT_READ_MIN_ROWS`  | `1024`        | Rows below which ClickHouse reads a range on one thread, sent on every vector-ranked read. `0` sends nothing, so ClickHouse's default applies.                                                 |
| `LOOM_VECTOR_COLD_READ_MS`                   | `150`         | Milliseconds of server time at which one statement of the vector leg makes the leg's `tier` `cold`.                                                                                            |

With the budget at `0`, no server writes an index row or reads an index, `hnsw` is
refused, and the index builds drop every index's storage about 90 seconds after they
read the setting. The chosen methods stay: with the budget unset or above `0` again
each index is built from nothing. What ClickHouse must be given for the index is in
[deployment](../operations/deployment.md#document-vector-index).
