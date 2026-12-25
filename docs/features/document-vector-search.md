# Document vector search method

The vector leg of [`knowledge.search`](knowledge.md#searching) ranks a namespace's
chunks by one of two methods, and an administrator of the namespace chooses which:

| Method        | What it does                                                                                     | Recall      | Cost                                                                             |
| ------------- | ------------------------------------------------------------------------------------------------ | ----------- | -------------------------------------------------------------------------------- |
| `brute_force` | Brute force (full scan): compares the query with every chunk of the namespace.                   | highest     | time grows with the namespace; no storage beyond the documents                   |
| `hnsw`        | HNSW index: takes candidates from a graph index, then ranks them by their distance to the query. | approximate | stores the vectors a second time, uses ClickHouse memory and takes time to build |

`brute_force` is the default, and a namespace that never set a method uses it. `hnsw`
is faster on a large namespace and can miss a near chunk the scan finds. A filtered
search reads the index only when its filters keep enough of the namespace's rows, and a
request that sends `brute_force: true` is ranked by the exact scan under either method
([how the vector leg was ranked](knowledge.md#how-the-vector-leg-was-ranked)).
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

| Field               | Holds                                                                                                                                                                                                                       |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `method`            | `brute_force` or `hnsw`: what was chosen.                                                                                                                                                                                   |
| `state`             | `off` (no index), `building` (a queued or held build among them), `ready` or `failed`.                                                                                                                                      |
| `serving`           | Whether a search of the namespace that sets only its query reads the index now. The search's own plan decides it, for the rows that search asks its vector leg for, so the status and that search agree.                    |
| `reason`, `detail`  | Why not, for a namespace whose method is `hnsw`: a word from the table below and one sentence.                                                                                                                              |
| `chunks_live`       | The namespace's live chunks under the serving embedding model.                                                                                                                                                              |
| `chunks_indexed`    | The rows the index holds.                                                                                                                                                                                                   |
| `dead_share`        | The share of index rows whose chunk is no longer live. The index is built again when it passes 20%.                                                                                                                         |
| `parts`             | The parts the index is in. ClickHouse's merges reduce them.                                                                                                                                                                 |
| `checked_recall`    | The recall@10 the build measured on this namespace's own chunks against the exact ranking, before a search read the index.                                                                                                  |
| `built_at`          | When the index first was ready.                                                                                                                                                                                             |
| `verified_at`       | When the index build last verified the index. A search reads an index verified in the last ten minutes.                                                                                                                     |
| `index_bytes`       | The index's bytes on disk.                                                                                                                                                                                                  |
| `memory_bytes`      | The bytes its graphs take loaded in ClickHouse's vector index cache, as the build counted them for the memory budget, or the block model of their parts before it has.                                                      |
| `memory_counted_by` | How: `observed`, the cache's growth when the build loaded the graphs, or `block_capacity`, the allocator's block model of their parts.                                                                                      |
| `budget_limit`      | The setting that queues or holds the build (`reason` `queued` or `held`), `vector_index_part_budget` or `vector_index_parts_per_org_max` among them; empty otherwise.                                                       |
| `table`             | The index table the namespace's index is placed in, such as `chunk_vectors_2` ([index tables](#index-tables-and-the-part-budget)); null before its first build places it.                                                   |
| `part_budget`       | To a platform admin: that table's active parts, or those of the table a first build would take, against `vector_index_part_budget`, and the share of `vector_index_parts_per_org_max` the org's parts take. Null otherwise. |
| `replicas`          | For an index searches can read: each ClickHouse replica, whether it has loaded the graphs, when, and after a restart how long it took ([warm-up](#warm-up-after-a-restart)). Empty otherwise.                               |
| `estimate`          | For an index of `chunks_live` chunks: `storage_bytes`, `memory_bytes` and `build_seconds`.                                                                                                                                  |
| `reference`         | The benchmark row nearest the namespace's size at the deployment's vector width: recall@10 and p95 of both methods for the default search. Null when it has no row.                                                         |
| `eligible`          | Whether `hnsw` may be set now.                                                                                                                                                                                              |
| `refusal`           | The sentence a set to `hnsw` would be refused with; empty when `eligible`.                                                                                                                                                  |
| `class_defaults`    | Every vector class with its default method ([vector classes](#vector-classes-and-their-default-method)).                                                                                                                    |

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

| `reason`              | A search that sets only its query is ranked by brute force because                                                                                                                                                                               |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `building`            | the index is being built, or built again after a change of the embedding model or a worn index                                                                                                                                                   |
| `merging`             | the index is in too many parts, or holds rows outside a graph; ClickHouse's merges fix both                                                                                                                                                      |
| `page_size`           | the deployment's default reranker takes a head of 42 hits or more (`LOOM_KNOWLEDGE_SEARCH_RERANK_TOP`), which asks for more candidates than an index read returns                                                                                |
| `filtered`            | a source assigned to the namespace has not been verified within the withhold bound (`LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_WITHHOLD_SECONDS`), or the namespace's sources could not be read, so the search leaves copies out and scans the namespace |
| `unverified`          | nothing vouched for the index in the last ten minutes                                                                                                                                                                                            |
| `erasure`             | an erasure reset the index, which is built again from an empty partition                                                                                                                                                                         |
| `fleet_upgrading`     | a server below this release is still live, so no index is verified until it is gone                                                                                                                                                              |
| `recall_check_failed` | the build measured recall below the floor on the namespace's own chunks and does not serve                                                                                                                                                       |
| `queued`              | the build waits for a free build slot (`budget_limit` names the bound); it starts on its own, oldest first                                                                                                                                       |
| `held`                | the build filled its index, and its graphs would pass the memory budget or the org's share of it, or fit and its recall check waits for a build slot (`budget_limit` names which); each pass checks again                                        |
| `disabled`            | every index is turned off for the deployment: `vector_index_memory_budget_bytes` is `0`                                                                                                                                                          |
| `warming`             | a ClickHouse replica has not loaded the graphs since it started, dropped them from its cache, or read them too slowly ([warm-up](#warm-up-after-a-restart))                                                                                      |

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
| the graph would pass the vector index memory budget, or the org's share of it                                | another namespace is set to `brute_force`, or an operator raises the setting the sentence names |
| the budget cannot be read: ClickHouse reports no vector index cache size                                     | it does                                                                                         |

A fact that cannot be read refuses `hnsw`. `brute_force` is never refused. A set
whose build would wait for a build slot is not refused: the build is `queued` and
starts on its own.

After a set to `hnsw` the index build copies the namespace's chunks into a staging
table that no search reads, has ClickHouse merge them and build their graphs there,
checks their recall against the exact ranking, and only then moves the parts into the
index and verifies it. Searches are ranked by brute force until then, and the status
answers `building`. A build that falls short of the floor never serves: the index that
served before keeps serving for an hour from the build's start, the time between two
audits, and the scan after that or when no index served. After a set
to `brute_force`, searches stop reading the index within about 30 seconds and the build
drops the index's storage about 90 seconds later; the documents are untouched.
[The index build](../architecture/clickhouse.md#the-index-row-is-written-first) has the
statements.

## Retention

A namespace whose chunks expire, by `LOOM_RETENTION_CHUNKS_DAYS` or its own
`retention_days`, takes the index like any other. Each index row carries its chunk's
`created_at`, and the index table takes the TTL of `chunks` without its warm tier, so a
row expires at the same instant as its chunk and leaves at the table's next TTL merge.
ClickHouse picks one per partition at most every `merge_with_ttl_timeout` (4 hours by
default), and on the index table the merge builds the merged part's graph, which can
take as long again. A search never returns a chunk its TTL removed: every row a search
returns is read from `chunks`. An expired chunk is returned, by the scan as through the
index, until the TTL merge of `chunks` removes it. A build copies no chunk past its
expiry, and the hourly audit builds the index again when it finds rows more than twice
`merge_with_ttl_timeout` past their expiry; the index serves until the new one moves in.
Rows that expired while a build ran wait for the TTL merge of the parts it moved in: the
audit builds again for them no sooner than twice that period and an hour after the build
ends. Under the Postgres authority a namespace's `retention_days` leaves its chunks and
their index rows alone, as it leaves the documents; `LOOM_RETENTION_CHUNKS_DAYS` still
applies to both.

A build that began while a server that writes index rows without their chunk's time was
live is built again once none is, in a namespace whose chunks expire: until then its
rows may hold the time of their copy.

## Warm-up after a restart

A ClickHouse replica keeps an index's graphs in its vector index cache and loads a graph
on the first read that needs it, which for a large graph takes longer than a search may
wait. Loom cannot choose the replica a search runs on, so a search reads the graphs only
once every replica of `LOOM_CH_CLUSTER` has loaded them since it started; until then it
is ranked by the scan, and the status answers `warming`. With no cluster set, the one
server is the only replica. A replica that does not answer, or a replica list that
cannot be read, leaves every index cold.

The index build loads the graphs. Each pass sends one read of every ready index to every
replica, records which replicas answered and when the read returned, by each replica's
own clock, and reads the cold indexes first, the most searched in the last hour first.
Once the pass's 100-second budget is spent it sends no more of these reads: the indexes
left keep the replicas as their rows recorded them, with the pass's cache misses marked
cold, until a later pass reads them. A replica reads as cold within 5 seconds of a
restart, from its uptime, and is warm again once a pass reads it. When a search on a
replica missed the cache on an index's graphs, a graph the cache dropped, the next pass
marks that replica cold for every index of the table and warms them again in the same
write, so only a replica that warm-up does not reach stays cold.

A ClickHouse of more than one replica needs `LOOM_CH_CLUSTER` set to its cluster. A
server that does not know the cluster answers each of these reads for itself, so behind
a balancer each read may reach another replica and the check covers only the server it
reached. Loom logs that once, and a pass that finds its warm-up answered by a replica
its replica list lacks counts its indexes cold under `replica="unread"`.

A graph read that takes longer than `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS` is cancelled and
the search is ranked by the scan; that namespace's searches then read the scan for 30
seconds in that process. A search the scan answered for either reason names the
namespace with `cold` in `vector_index_skipped` and in the documents leg's
`coverage.legs[].tier`, and its `loom.agent_events` row carries `out_vector_fallback`
= `cold`.

`replicas` in the status names each replica: by host name to a platform administrator,
and by its place among the replicas (`1`, `2`, ...) to anyone else. `warmup_seconds` is
the time from the replica's last restart until the build found the graphs loaded on it.
`loom knowledge vector-search status` prints one line a replica, and the dashboard one
row a replica. `loom.vector_index.cold_scopes` counts the ready document indexes each
replica has not loaded, and every one under `replica="unread"` when the build could not
read the replica list.
[`LoomVectorIndexCold`](../operations/alerts.md#loomvectorindexcold) fires when one
stays above zero for 15 minutes.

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
`held` and drops nothing. Writes keep copying into the held index, searches scan, or
read the index a rebuild replaces for an hour from the build's start, and each pass
checks again, so the build goes on once there is room and a build slot is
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

## Index tables and the part budget

ClickHouse builds a graph for each active part, and a search plans over the parts of the
table it reads, so the document index spreads over four index tables, `chunk_vectors`
and `chunk_vectors_2` to `chunk_vectors_4`, each kept within
`LOOM_VECTOR_INDEX_PART_BUDGET` active parts. A namespace's first build places its index
in the table, of the first `LOOM_VECTOR_INDEX_TABLES_PER_CLASS`, with the fewest active
parts under the budget, the first of those on a tie, and the namespace stays there: a
build begun again, the writes and the searches use that table, and the status names it
(`table`). An index built before there were four tables stays in `chunk_vectors`.

With every table offered at the budget, or on a managed ClickHouse service with all its
tables together at four times it, a first build is held before it starts, under
`vector_index_part_budget`, and a set to `hnsw` is refused with that sentence. While
`LOOM_VECTOR_INDEX_PARTS_PER_ORG_MAX` is below 1, an org whose partitions hold that
share of the budget in every table with room is held and refused the same way, under its
own name. A held namespace's searches scan, each pass checks again, and no write is ever
refused for the part budget: inserts go on while every table is at it. An index that is
placed keeps its table and keeps serving past the budget. Each table's active parts are
exported as `loom.vector_index.parts` beside `loom.vector_index.part_budget`, and
[`LoomVectorIndexBudget`](../operations/alerts.md#loomvectorindexbudget) fires when one
holds 80% of the budget or more for 15 minutes; a table that crosses 80% is also logged
once by the build.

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
| `hnsw`        | A graph index. Documents and memory.                                                                                                                           |

A document search reads the documents default: a namespace keeps the method its row
stores, a stored `brute_force` read as the class's scan (`codes_first` on a coded
column, else `exact`), and one with no row takes the default, `exact` and `codes_first`
each ranked by its own scan. An index is built only for a namespace whose row stores
`hnsw`, so one whose `hnsw` comes from the default alone is ranked by the class's scan.
A memory search ranks a scope with no memory `method` row by the memory default, and so
does a write's conflict check candidate read: `exact` keeps the fact statement off the
codes, and `hnsw` is ranked by the scan, since a graph is built only for a namespace whose
memory `method` row says `hnsw`
([vector methods of memory scopes](../architecture/memory-architecture.md#vector-methods-of-memory-scopes)).
No search reads the other defaults. A default is changed by a platform administrator
(`/v1/admin/settings.set`), and a method this release does not serve for the class is
refused.

A later release can store a method this one does not serve, such as `ivf`, or a method
for another class or for a part of a namespace. This release ranks a namespace whose
stored method it does not serve by the class's scan, so while a fleet runs both
releases a search returns the same rows from either. A set to `brute_force` over such a
stored method writes `brute_force`.

## Threshold reports

A scan slows as its scope grows, and a graph stops paying for itself when most of its
reads are filtered. Every five minutes a background worker, the vector method watch,
measures each vector scope against the threshold of the method it serves and lists the
scopes that come near it. It never changes a method: an administrator reads the list and
decides.

A scope is a namespace's documents, one memory scope (`private`, `shared` or `chunks`), a
namespace's rows of another vector class, a mirror of documents (listed under the
namespace that owns it, with scope `mirror`) or a derived shadow (listed under its
target, with scope `derived`). Its share is that of the method it serves now:

- `exact`: its rows over the exact-scan threshold of its class;
- `codes_first`: its rows over the scan threshold of its class;
- `hnsw`: the largest of its graph's loaded bytes over the org's share of the vector
  index memory budget, its active parts over the part budget, and its rebuild time over
  22 hours.

The private memory scope, below the report share, reads its write-time conflict check's
p95 over 200 ms instead when that is larger: `binding` says which term binds. A scope is listed
(`report`) at `LOOM_VECTOR_METHOD_REPORT_SHARE` of its threshold, reads `over` at
`LOOM_VECTOR_METHOD_CHECK_SHARE`, and leaves the list only below
`LOOM_VECTOR_METHOD_CLEAR_SHARE`, so a scope near one share does not flap. A built graph
is reported as not helping when at least 100 of its reads in the last hour were filtered,
key-range or version-resolved past what the graph serves (sent to the scan, or left short
by their filters) and they reach `LOOM_VECTOR_METHOD_NOT_HELPING_SHARE`, or when its rows
fall below half the index minimum. A read the graph serves under its filters counts as
served. A namespace configured `hnsw` that never built its graph is never reported as not
helping: it serves the scan, as it should. A scope the watch no longer measures (its rows
are gone, or its org takes no work) leaves the list two hours after its last
measurement.

Each entry gives the scope's rows, its share, the term that binds it, its projected p95
and CPU time per search at its read rate (measured over the last hour from 100 reads, else
one read a second), its share of the deployment's scan CPU, and the served methods that
would bring it back under the report share, cheapest first, with the estimate of the
first. A mirror's method is fixed, so its entry recommends nothing. The list is ranked by
scan CPU share, then share.

Where to read it:

- the **Index methods** tab of the dashboard's **Health** page, for an org admin (a
  platform admin can read every org at once);
- `loom knowledge vector-search report` (`--every-org` for a platform admin, `--all` for
  every page, `--json`);
- `loom doctor --capacity --check`, which fails while a scope reads `over`, while the
  watch's state cannot be read, or when the watch has not completed a pass in 15 minutes,
  and warns while one is listed;
- `knowledge.vector_search_status`, whose `threshold_state`, `binding`, `share`,
  `recommended` and the fields beside them give the namespace's documents report;
- the incidents `vector_method_threshold` and `vector_method_not_helping`
  ([`ops.incidents`](../reference/operations/ops.md#opsincidents)) and the alerts
  [`LoomVectorMethodThreshold`](../operations/alerts.md#loomvectormethodthreshold) and
  [`LoomVectorMethodNotHelping`](../operations/alerts.md#loomvectormethodnothelping),
  from the gauges `loom.vector.threshold_share`, `loom.vector.scope_rows` and
  `loom.vector.not_helping_scopes`
  ([telemetry](observability/telemetry.md)).

## Settings

All are live settings ([configuration](../reference/configuration.md)).

| Setting                                      | Default                                                  | Meaning                                                                                                                                      |
| -------------------------------------------- | -------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES`      | unset                                                    | The bytes of each replica's vector index cache every graph may take, counted as loaded. Unset: 80% of the cache. `0` turns every index off.  |
| `LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX`     | `1.0`                                                    | The share of the budget one org's graphs may take; past it only that org's builds are held.                                                  |
| `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT`         | `2`                                                      | Builds of an index that has never been ready running at once in the deployment; the others wait `queued`.                                    |
| `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG` | `1`                                                      | Of those, builds of one org at once.                                                                                                         |
| `LOOM_VECTOR_INDEX_PART_BUDGET`              | `2500`                                                   | The active parts one index table may take before no new index is placed in it (four times this for a managed ClickHouse service as a whole). |
| `LOOM_VECTOR_INDEX_TABLES_PER_CLASS`         | `4`                                                      | The index tables of a class a new index may be placed in, the first ones, 1 to 4. An index keeps the table it was placed in.                 |
| `LOOM_VECTOR_INDEX_PARTS_PER_ORG_MAX`        | `1.0`                                                    | The share of the part budget one org's partitions may hold in a table a new index of the org is placed in.                                   |
| `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`     | `200000`                                                 | The live chunks a namespace needs before `hnsw` may be set.                                                                                  |
| `LOOM_VECTOR_METHOD_DEFAULT_DOCUMENTS`       | `hnsw`                                                   | The default method of the documents class: `exact`, `codes_first` or `hnsw`.                                                                 |
| `LOOM_VECTOR_METHOD_DEFAULT_MEMORY`          | `codes_first`                                            | The default method of the memory class: `exact`, `codes_first` or `hnsw`.                                                                    |
| `LOOM_VECTOR_METHOD_DEFAULT_<CLASS>`         | `codes_first`                                            | The default method of each other class (`CODE`, `CONVERSATIONS`, `ENTITIES`, `TRACKER`, `OTHER`): `exact`, `codes_first` or `hnsw`.          |
| `LOOM_VECTOR_HNSW_EF_SEARCH`                 | `256`                                                    | The graph's candidate list while a search reads it, at least the candidates the read asks for.                                               |
| `LOOM_VECTOR_HNSW_RESCORE_MULTIPLIER`        | `8.0`                                                    | The candidates an index read asks for per row of its page, at least 60, each rescored at full precision.                                     |
| `LOOM_VECTOR_FILTER_POSTFILTER_MIN_SHARE`    | `0.3`                                                    | The share of a namespace's rows a search's filters, or the caller's label removals, must keep for the index to serve it.                     |
| `LOOM_VECTOR_FILTER_FETCH_MULTIPLIER`        | `10.0`                                                   | How many times its candidates a filtered index read asks for.                                                                                |
| `LOOM_VECTOR_INDEX_CANDIDATE_CEILING`        | `1000`                                                   | The most candidates an index read asks for; a search that needs more is ranked by the scan.                                                  |
| `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS`          | `1000`                                                   | The milliseconds a search's graph read may take, 100 to 5,000; a slower read is answered by the scan ([warm-up](#warm-up-after-a-restart)).  |
| `LOOM_VECTOR_METHOD_THRESHOLD_<CLASS>`       | `2200000` for documents, `1070000` for every other class | The rows of one scope past which a `codes_first` scan of it no longer meets the search latency bar.                                          |
| `LOOM_VECTOR_METHOD_THRESHOLD_EXACT_<CLASS>` | `300000` for documents, `160000` for every other class   | The rows of one scope past which an `exact` scan of it no longer meets the search latency bar.                                               |
| `LOOM_VECTOR_METHOD_NOT_HELPING_SHARE`       | `0.5`                                                    | The share of a graph's reads, filtered, key-range or version-resolved, past which the graph is reported as not helping.                      |

With the budget at `0`, no server writes an index row or reads an index, `hnsw` is
refused, and the index builds drop every index's storage about 90 seconds after they
read the setting. The chosen methods stay: with the budget unset or above `0` again
each index is built from nothing. What ClickHouse must be given for the index is in
[deployment](../operations/deployment.md#document-vector-index).

The thresholds, the codes-first shortlist multiplier, the graph's search and filter
settings, the part budget and the index minimum can be measured for a deployment's
capacity class and stored as these settings by the documents class run
([class run](../benchmarks/results.md#class-run)).

Three more settings, read at startup, set the report's shares of a threshold:
`LOOM_VECTOR_METHOD_REPORT_SHARE` (`0.8`), `LOOM_VECTOR_METHOD_CHECK_SHARE` (`1.0`) and
`LOOM_VECTOR_METHOD_CLEAR_SHARE` (`0.5`). The clear share must be below the report share,
which must not exceed the check share.

## Where to use it

Where a person or a program reaches each operation of this page that is not served the
same way everywhere: the dashboard, the command line and MCP. HTTP and the five SDKs serve
every operation.

- `knowledge.vector_search_report`
  ([reference](../reference/operations/knowledge.md#knowledgevector_search_report)): an
  org admin reads it on the Index methods tab of the dashboard's Health page, and with
  `loom knowledge vector-search report` or `loom call knowledge.vector_search_report`. It
  is not served over MCP.
