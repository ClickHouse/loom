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
set a method follows the documents default: by the scan where that is `ivf`, and where
it is `hnsw` by the scan until its graph is built, which begins on its own once the
namespace is large enough ([automatic graph builds](#automatic-graph-builds)).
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
about documents. In the dashboard, the **Vector search** tab of a namespace's
**Settings** reads every class and scope and sets their methods after a dry run
([in the dashboard](#in-the-dashboard)).

## When to choose `hnsw`

Stay on a scan unless all of these hold: the namespace holds more chunks than
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`; its documents change rarely; most searches
carry no tag, date, class, format or source filter; the vector index memory budget
holds the graph and the disk holds the vectors twice. A namespace whose documents are
rewritten often is not a place for the index: each rewrite leaves a dead row, and the
index is built again from nothing when they pass 20% of it. While the documents default
is `hnsw`, a namespace that follows it gets its graph past that size with no set
([automatic graph builds](#automatic-graph-builds)); set a scan to keep one on its scan.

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
  Vector copy: ready
  whole namespace: configured hnsw; serving codes_first; building 61%
    The graph is being built; compressed scan serves until it passes its recall check.
    2,939,445 rows; 1,790,210 indexed; loaded 1.4 GiB (block model); 14 parts
    Index table: chunk_vectors_2 (812 of 2,500 parts; your organization holds 18% of its share).
memory (default codes_first)
  whole namespace: configured codes_first; serving codes_first; ready
Other class defaults: code codes_first, conversations codes_first, entities codes_first, tracker codes_first, other codes_first.
Organization budget use: memory 42%, parts 18%
```

The last line is an admin's alone (`org_budget`): the org's loaded graphs over its share
of the memory budget (`memory_share`), and once the namespace's index is placed, or while
a move off its graph keeps that graph serving, the org's active parts in that index table
(`chunk_vectors` for an index with no graph slot row) over its share of the part budget
(`parts_share`). The index table's own parts are printed to a platform admin alone.

A scope no build moves on prints no phase, as the dashboard shows none, and its sentence,
on the next line, says why it is scanned. That is a scope on a class default that no build
reads, as its reason says (`default_not_built`): its status says `queued`, yet nothing
begins until the method is set for it. It is also, while every index is switched off
(`disabled`), every scope of any class on a graph or clusters, set for it or its class
default, which its scan then serves: its status keeps the phase its rows hold, such as
`queued`, `building` or `ready`, and nothing begins until the budget is raised. A default
whose build is coming, such as a graph the build's discovery queued or one that waits for
its back-fill or for room in the memory budget, prints its phase. A cluster count follows
`serving ivf` alone, as the dashboard shows it, and a copy filled again prints its start,
then `(copy rows were missing)`.

The documents whole-namespace scope answers:

| Field                                | Holds                                                                                                                                                                                                                                                                |
| ------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `configured`, `source`               | The method set (`override`), the class default (`default`), or the scan the upgrade kept the namespace on (`upgrade`, [below](#namespaces-the-upgrade-kept-on-their-scan)).                                                                                          |
| `serving`                            | What a search of the namespace that sets only its query reads now. The search's own plan decides it, for the rows that search asks its vector leg for, so the status and that search agree.                                                                          |
| `phase`, `progress`                  | `ready`, `queued`, `building`, `verifying`, `held`, `failed`, `backfilling`, `clustering`, `warming` or `below_minimum`, with a whole percent while a build runs.                                                                                                    |
| `reason`, `detail`                   | Why `serving` is not `configured`, or why the newest build failed while the graph it was to replace still serves: a word from the table below and one sentence.                                                                                                      |
| `rows`, `indexed_rows`               | The namespace's live chunks under the serving embedding model, and the rows the index holds.                                                                                                                                                                         |
| `dead_share`                         | The share of index rows whose chunk is no longer live. The index is built again when it passes 20%.                                                                                                                                                                  |
| `parts`, `partitions`                | The parts and partitions the index is in. ClickHouse's merges reduce the parts.                                                                                                                                                                                      |
| `recall`                             | The recall@10 the build measured on this namespace's own chunks against the exact ranking, before a search read the index.                                                                                                                                           |
| `built_at`, `verified_at`            | When the index first was ready, and when the index build last verified it. A search reads an index verified in the last ten minutes.                                                                                                                                 |
| `memory_bytes`, `memory_counted_by`  | The bytes its graphs take loaded in ClickHouse's vector index cache, as the build counted them for the memory budget (`observed`), or the allocator's block model of their parts (`block_capacity`).                                                                 |
| `storage_bytes`                      | The index's bytes on disk.                                                                                                                                                                                                                                           |
| `budget_limit`                       | The setting that queues or holds the build (`reason` `queued` or `held`), `vector_index_part_budget` or `vector_index_parts_per_org_max` among them; empty otherwise.                                                                                                |
| `replicas`                           | For a graph searches can read: each ClickHouse replica, whether it has loaded the graph, when, and after a restart how long it took ([warm-up](#warm-up-and-fallback)). Empty otherwise.                                                                             |
| `fallback`                           | What a search reads while the graph cannot serve: `copy` or `exact` ([fallback](#what-a-search-reads-while-the-graph-cannot-serve)).                                                                                                                                 |
| `table`                              | The index table the namespace's index is placed in, such as `chunk_vectors_2` ([index tables](#index-tables-and-the-part-budget)); null before its first build places it, and on a scope not configured `hnsw` unless a move off the graph keeps that graph serving. |
| `part_budget`                        | To a platform admin: that table's active parts, or those of the table a first build would take, against that table's part budget, and the share of `vector_index_parts_per_org_max` the org's parts take. Null otherwise.                                            |
| `clusters`, `generation`, `ivf`, ... | For a namespace read through clusters ([below](#namespaces-read-through-clusters)).                                                                                                                                                                                  |
| `refused`                            | For an admin: the sentence each method would be refused with now.                                                                                                                                                                                                    |
| `warnings`                           | Facts worth reading first, one sentence each.                                                                                                                                                                                                                        |

A viewer reads the method, the state, the sentences and the figures of the documents
whole-namespace scope; no viewer reads another scope's sizes, an agent's id, the
refusals or the deployment's state. Every build checks its recall on the namespace's own
chunks and does not serve below the floor.

| `reason`              | A search that sets only its query is ranked by a scan because                                                                                                                                                                                                                                                                                                                                                                                                    |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `below_min_size`      | the method is the class default, `hnsw`, and the namespace holds fewer chunks than `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`: the phase is `below_minimum`, and the graph's build begins on its own past that size ([automatic graph builds](#automatic-graph-builds))                                                                                                                                                                                            |
| `backfill_pending`    | the method is the class default, `hnsw`, and the namespace is past the minimum, but a source of it has not completed its first full listing: the phase is `queued`, and the graph's build begins on its own once every source has                                                                                                                                                                                                                                |
| `over_budget`         | the method is the class default, `hnsw`, and the namespace is past the minimum, but its graph would pass the memory budget or the organization's share of it: the phase is `queued`, and the graph's build begins on its own once it fits                                                                                                                                                                                                                        |
| `default_not_built`   | the method is a class default no build reads, `ivf`, or `hnsw` for a scope other than the whole namespace: the phase is `queued`, and a set of the method begins the build                                                                                                                                                                                                                                                                                       |
| `not_built`           | no build has begun                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `building`            | the index is being built, or built again after a change of the embedding model or a worn index                                                                                                                                                                                                                                                                                                                                                                   |
| `moving`              | the namespace moves to another method, whose recall the index build checks on the namespace's own chunks first: until it passes, the method it moves from serves (`serving` names it), a graph included                                                                                                                                                                                                                                                          |
| `merging`             | the index is in too many parts, or holds rows outside a graph; ClickHouse's merges fix both                                                                                                                                                                                                                                                                                                                                                                      |
| `page_size`           | the deployment's default reranker takes a head of 42 hits or more (`LOOM_KNOWLEDGE_SEARCH_RERANK_TOP`), which asks for more candidates than an index read returns                                                                                                                                                                                                                                                                                                |
| `filtered`            | a source assigned to the namespace has not been verified within the withhold bound (`LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_WITHHOLD_SECONDS`), the namespace's sources could not be read, or a source set to withhold is past its deletion bound ([document sources](../architecture/document-sources.md#a-source-past-its-deletion-bound)), so the search leaves those documents out and scans the namespace; or the caller's reads leave rows of the namespace out |
| `unverified`          | nothing vouched for the index in the last ten minutes                                                                                                                                                                                                                                                                                                                                                                                                            |
| `erasure`             | an erasure reset the index, which is built again from an empty partition                                                                                                                                                                                                                                                                                                                                                                                         |
| `fleet_upgrading`     | a server below this release is still live, so no index is verified until it is gone                                                                                                                                                                                                                                                                                                                                                                              |
| `recall_check_failed` | the build measured recall below the floor on the namespace's own chunks and does not serve. A rebuild of a worn index whose stamp was fresh keeps that index's graph serving until an hour after the build began, with this reason and `serving` `hnsw`. A move to another method that falls short keeps the method it moves from serving, a graph until an hour after the move began, with this reason and the recall it measured                               |
| `materialize_failed`  | the mutation that builds the graphs in the staging table was killed, or an attempt of it still failed an hour after it was created; the build does not serve, and a worn index's graph keeps serving as above                                                                                                                                                                                                                                                    |
| `queued`              | the build waits for a free build slot (`budget_limit` names the bound); it starts on its own, oldest first                                                                                                                                                                                                                                                                                                                                                       |
| `held`                | the build filled its staging table, and its graphs would pass the memory budget or the org's share of it, or fit and it waits for a build slot to build them or check their recall (`budget_limit` names which); each pass checks again                                                                                                                                                                                                                          |
| `disabled`            | every index is turned off for the deployment: `vector_index_memory_budget_bytes` is `0`                                                                                                                                                                                                                                                                                                                                                                          |
| `warming`             | a ClickHouse replica has not loaded the graph since it started, dropped it from its cache, or read it too slowly; a ready index's phase is `warming` ([warm-up](#warm-up-and-fallback))                                                                                                                                                                                                                                                                          |
| `copy_not_clustered`  | the namespace's coded copy holds at least `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS` rows, and its graph waits for that copy to be clustered and verified; the phase, progress, recall and `budget_limit` are the clusters build's ([large namespaces](#a-large-namespace-has-its-coded-copy-clustered))                                                                                                                                                           |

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
build again, and the method of a `failed` move, which starts the move again. The call
is audited.

A set is refused, and writes nothing, with one sentence:

| Refused                                                                                                                                                                                                                            | Method          | Until                                                                                         |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------- | --------------------------------------------------------------------------------------------- |
| 409 `not_eligible`: a ClickHouse replica runs a release older than 26.8.66.20, the oldest Loom runs on, or its release is unread                                                                                                   | `hnsw`          | ClickHouse is upgraded                                                                        |
| 409 `not_eligible`: the namespace is an access mirror or a code store                                                                                                                                                              | `hnsw`, `ivf`   | never: Loom keeps those for its own rows                                                      |
| 409 `not_eligible`: the budget cannot be read: ClickHouse reports no vector index cache size                                                                                                                                       | `hnsw`, `ivf`   | it does                                                                                       |
| 409 `not_eligible`: the namespace's index is not placed yet, or failed with no `graph/documents` slot, and every index table it could take is at its part budget, the org holds its share of it in each, or their parts are unread | `hnsw`          | a table has room, or a platform admin raises the setting or limit the sentence names          |
| 422 `budget_exceeded` or `org_share_exceeded`: the graph or router would pass the vector index memory budget, or the org's share of it                                                                                             | `hnsw`, `ivf`   | another namespace is set to a scan, or a platform admin raises the setting the sentence names |
| 422 `budget_exceeded`: every index is switched off for the deployment                                                                                                                                                              | `hnsw`, `ivf`   | a platform admin unsets `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` or raises it                  |
| 503 `rollout_incomplete`: a server below this release is live                                                                                                                                                                      | any, on a write | the rolling upgrade is over and no such server is live                                        |

A fact that cannot be read refuses the methods of its row. The part budget refuses as a
state of the deployment, as the other 409 rows do, not as a cost of the change, so an
admin's status names it in `refused` before any set; the sentence names the budget and
what bounds it, `vector_index_part_budget` or, where every table's budget is under the
setting, half the `max_parts_in_total` ClickHouse holds each table to, and the tables'
parts stay a platform admin's figures (`part_budget`). A held build's sentence names the
bound the same way. A scan
is never refused by the deployment's state or the namespace's, and neither is `default`
unless it queues the graph of the documents default, `hnsw`, which is refused as a set
of `hnsw` is. A set of any method over the graph of the documents default, and a
`default` that queues or keeps one, also waits for every server to run a release that
builds the graphs of the class default. A set whose build would wait for a build slot is
not refused: the build is `queued` and starts on its own.

After a set to `hnsw` the index build copies the namespace's chunks into a staging
table that no search reads, has ClickHouse merge them and build their graphs there,
checks their recall against the exact ranking, and only then moves the parts into the
index and verifies it. Searches are ranked by a scan until then, and the status answers
`building`. A build that falls short of the floor never serves. When it rebuilds a worn
index whose stamp was fresh, that index's graph keeps serving for an hour from the
build's start, the time between two audits, and the scan after that; any other build
leaves searches scanning.

A set to `exact`, `codes_first` or `ivf` moves the namespace to it only once the index
build has checked its recall on the namespace's own chunks, the same floor as a build's:
until then the method it moves from serves, the graph included, and the status answers
`moving`. `exact` passes at the next pass; `codes_first` is read as a search reads the
coded copy, codes first, and `ivf` through the clusters searches would read, or as one
cluster before any are built. Once the check passes, searches stop reading the graph
within about 30 seconds and the build drops the index's storage about 90 seconds later;
the documents are untouched. An `ivf` build begins after that. A move that falls short
is `failed` with `recall_check_failed` and the recall it measured, and its graph serves
until an hour after the move began, the time between two audits, and the scan after
that, when its storage is dropped. Setting `hnsw` again during a move, a failed one
included, builds the graph again from an empty partition with the scan serving until it
is ready, as a set of `hnsw` over a scan does
([why](../architecture/vector-index-methods.md#moves-to-a-scan-or-to-clusters)). A
namespace that follows a documents default of `ivf` reads no clusters: the class's scan
of the coded copy serves it. A set to `default` while that default is `ivf` therefore
moves the namespace to that scan: from a graph or another scan the move is checked as
its searches will read it; from the clusters of an `ivf` set the namespace goes to the
scan at once, with no check; and a namespace the scan serves already sees no change. A
set from such a namespace moves from the scan: `codes_first` serves at once, and so does
`exact` where the scan is `exact`; the scan serves until a move to `ivf`, or to `exact`
from a `codes_first` scan, passes its check. A set to `default` over another method
while the documents default is `hnsw` queues the graph's build at once, whatever the
namespace's size, and its dry run weighs that graph; a namespace whose graph is ready
keeps it. On a namespace that already follows that default with no graph asked for, a
set to `default` builds nothing: the graph comes [on its own](#automatic-graph-builds)
past the minimum, and the dry run states the scan's costs with `default_not_built`.
[The index build](../architecture/clickhouse.md#the-index-row-is-written-first) has the
statements.

## Automatic graph builds

While the documents default is `hnsw`, a namespace with no method of its own gets its
graph once it is large enough, with no set. Once an hour for each organization, the
index worker counts each such namespace's live chunks under the serving embedding model,
and queues the graph's build of each one that holds at least
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`, whose document sources have each completed
their first full listing, and whose graph fits the memory budget and the organization's
share of it; a namespace with no source qualifies on its size and the budget alone. The
budget is weighed as for a set of `hnsw`, beside the organization's graphs still to
load, of every index (those queued in an earlier hour among them, and none whose build
failed), the largest namespace first, each graph counted against it for the next, so no
graph is queued that the organization's own graphs would leave waiting `held`. Another
organization's graphs count once they load, so one of its builds can still take the room
first. The build is the one a set of `hnsw` begins: a staging table, a recall check,
then the move into the index, within the same build slots and memory budget. Until the
build is queued, searches rank the namespace by its scan; from then until the graph
serves, by its fallback ([below](#what-a-search-reads-while-the-graph-cannot-serve)).
Its status reads:

| Phase                | `reason`             | The namespace                                                                                                                                                                                                                 |
| -------------------- | -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `below_minimum`      | `below_min_size`     | holds fewer chunks than the minimum; a search names it `below_min_size` too                                                                                                                                                   |
| `queued`             | `backfill_pending`   | is past the minimum, and a source of it has not completed its first full listing                                                                                                                                              |
| `queued`             | `over_budget`        | is past the minimum, and its graph would pass the memory budget or the org's share                                                                                                                                            |
| `queued`, ...        | the build's          | has its graph's build queued or running, as after a set of `hnsw`                                                                                                                                                             |
| the clusters build's | `copy_not_clustered` | holds `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS` rows, and its graph, which never served before its copy's first clusters build was queued, waits for those clusters ([below](#a-large-namespace-has-its-coded-copy-clustered)) |

A namespace counted past the minimum reads `below_minimum` until the next hourly count.
Access mirrors, code stores and derived shadows, which Loom keeps for its own rows, get
no automatic graph whatever their size: a search ranks them by their scan and names no
reason. When the sources' sync state cannot be read, the worker queues nothing, keeps
the lists of its last count and tries the organization again five minutes later.
The worker starts counting once every live server runs a release that builds these
graphs and the organization's upgrade step is done ([below](#namespaces-the-upgrade-kept-on-their-scan)),
and counts nothing while every index is turned off. The build's start is counted in
`loom.vector_index.builds` with the reason `auto`, and when the graph first serves the
audit log records `vector_index.method_serving` with `reason` `auto`. A namespace stays
on its scan when an admin sets a scan for it; a set of `default` over a scan builds the
graph at once, whatever the namespace's size. When a platform admin changes the documents
default from `hnsw`, the index build drops every graph that follows the default, and the
namespaces are ranked by the new default.

## In the dashboard

The **Vector search** tab of a namespace's **Settings**, and of a shared collection's
**Settings…** in the Library, shows a table for each vector class the namespace holds, a
row for each scope: the method set, with **Class default** under it while the scope
follows the class default (on a derived shadow **Default (the shadow's scan)**, since a
shadow takes the scan that ranks its rows whatever the class default) and, under `hnsw`,
what its searches fall back to; the method searches read now, with the clusters of a
clustered read; and the state. The state is the phase with its progress, as in **Waiting
for a build slot**, **Clustering 42%** or **Loading on replicas**, then the server's
sentence, each warning, the clusters line the command prints, and for a ready graph its
checked recall, its sizes and one line per replica. A scope no build moves on shows no
phase, as the command prints none, and is not read again for it: its sentence says why it
is scanned. That is a scope on a class default that no build reads (reason
`default_not_built`, phase `queued`), and, while every index is switched off (reason
`disabled`, in whatever phase its rows hold), any scope of any class on a graph or
clusters, set for it or its class default, which its scan then serves. A default whose
build is coming shows its phase, as **Waiting for a build slot**. Under each class's name
the coded copy reads as the command prints it,
`Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows)`, then its start and, for a
copy filled again, `(copy rows were missing)`.
Above the tables are the org's share of the vector index budget and each class's default,
read-only; a platform admin gets a link to the default on **Deployment settings**. The
status is read again every ten seconds while a copy fills or a scope waits for a build
slot, builds, verifies, backfills, clusters or loads, and a screen reader hears each scope
whose phase changed.

An admin of the namespace, or of the collection, gets **Change** on each row a set reaches
(not on the `chunks` memory scope or mirrored sources). The
dialog lists the four methods with what each does and, while the scope has a method of its
own, the default that clears it: **Class default** with the class default's method, or on
a derived shadow **Default (the shadow's scan)**, which names no method. It opens on the
first method the [threshold report](#threshold-reports) recommends that the server does
not refuse now, else on the one the scope holds. Picking another method sends the dry run
`loom knowledge vector-search set` sends without `--apply` and shows its figures and
warnings; a newer pick drops the answer of the one before. Beside `hnsw` on a documents
scope it offers **When the graph cannot serve** ([below](#warm-up-and-fallback)): a pick
of it is weighed with the method, or alone, with its cost line, while the method stays.
**Confirm** sends the change once the dry run has answered, and **Cancel** sends nothing.
A method the class does not serve, as **Clusters (IVF)** for code, or one the server
refuses now is unavailable with its sentence and sends no dry run; a failed build offers
**Retry build**, and Confirm stays disabled when the server did not take the class or the
scope sent. A scope that follows a default no build reads takes the default's own method
like any other, and opens on it with no dry run while the server refuses it. Anyone else
reads the same tables with no **Change**.

Health links here: each row of the current org on the **Index methods** tab opens the
Vector search tab of the namespace that sets it, and for an admin of the namespace, the
namespace section of **Is it good** lists each scope of the namespace past its method's
threshold, or whose graph is not helping, with **Review in Vector search**.

## Warm-up and fallback

A ClickHouse replica keeps an index's graphs in its vector index cache and loads a graph
on the first read that needs it, which for a large graph takes longer than a search may
wait. Loom cannot choose the replica a search runs on, so a search reads the graphs only
once every replica of `LOOM_CH_CLUSTER` has loaded them since it started; until then it
reads the namespace's fallback ([below](#what-a-search-reads-while-the-graph-cannot-serve)),
and the status answers reason
`warming`, and phase `warming` unless a rebuild is under way. With no cluster set, the
one server is the only replica. A replica that does not answer, or a replica list that
cannot be read, leaves every index cold.

The index build loads the graphs. Each pass sends one read of every ready index to every
replica, records which replicas answered and when the read returned, by each replica's
own clock, and reads the cold indexes first, the most searched in the last hour first.
Once the pass's 100-second budget is spent it sends no more of these reads: the indexes
left keep the replicas as their rows recorded them, with the pass's cache misses marked
cold, until a later pass reads them. A read that fails on the index itself, not at its
time limit or on a ClickHouse that is busy or not reached, marks the index cold on every
replica, so its searches take the scan rather than a graph read that fails. A replica reads as cold within 7 seconds of a restart, from its uptime,
and is warm again once a pass reads it. When a search on a replica missed the cache on
an index's graphs, a graph the cache dropped, whether the search finished or passed its
time limit, the next pass marks that replica cold for every index of the table and warms
them again in the same write, so only a replica that warm-up does not reach stays cold.

A ClickHouse of more than one replica needs `LOOM_CH_CLUSTER` set to its cluster. A
server that does not know the cluster answers each of these reads for itself, so behind
a balancer each read may reach another replica and the check covers only the server it
reached. Loom logs that once, and a pass that finds its warm-up answered by a replica
its replica list lacks counts its indexes cold under `replica="unread"`.

A graph read that takes longer than `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS` is cancelled and
the search reads its fallback; that namespace's searches then read it for 30 seconds in
that process. A search the fallback answered for either reason names the namespace with
`cold` in `vector_index_skipped`, its documents leg's `coverage.legs[].tier` is `cold`,
and its `loom.agent_events` row carries `out_vector_fallback` = `cold`. A search that
could not read the graph even were it loaded everywhere, such as one past the candidate
ceiling or one whose filters keep too few of its rows, names that reason instead in
`vector_index_skipped` and `out_vector_fallback`, and its tier is not `cold`: `cold`
names only a scan the warm-up would have spared.

`replicas` in the status names each replica: by host name to a platform administrator,
and by its place among the replicas (`1`, `2`, ...) to anyone else. `warmup_seconds` is
the time from the replica's last restart until the build found the graphs loaded on it.
When the replica list cannot be read, `replicas` lists the replicas the warm-ups
recorded, none of them warm, and `degraded` names `knowledge: vector_replicas_unread`.
`loom knowledge vector-search status` prints one line a replica, and the dashboard one
row a replica. `loom.vector_index.cold_scopes` counts the ready document indexes each
replica has not loaded, and every one under `replica="unread"` when the build could not
read the replica list.
[`LoomVectorIndexCold`](../operations/alerts.md#loomvectorindexcold) fires when one
stays above zero for 15 minutes.

### What a search reads while the graph cannot serve

A namespace whose graph is asked for, set to `hnsw` or following the documents default
once an [automatic build](#automatic-graph-builds) or a set of the default asked for its
graph, reads its fallback when that graph cannot serve a search: while the graph is
built, built again after an erasure, cold on a replica or unverified, with every index
turned off for the deployment, and for a search the graph cannot answer, such as one
whose filters keep too few of its rows. A search that asks for brute force takes the
exact scan whatever the fallback.

| Fallback         | A search reads                                                                                                                                                                                                     |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `copy` (default) | the namespace's coded copy: its nearest clusters once they are clustered and verified, as a namespace set to `ivf` is read ([below](#namespaces-read-through-clusters)), else a codes-first scan of the whole copy |
| `exact`          | a full-precision scan of the namespace's vectors                                                                                                                                                                   |

The clusters serve a search that sets no filter, asks for no more candidates than
`LOOM_VECTOR_INDEX_CANDIDATE_CEILING` and holds no withheld source or rows the caller's
reads leave out; any other search, and one whose read of the clusters failed in the last
30 seconds, takes the scan. A graph read that passes its time limit is answered by the
scan in that request, and the namespace's next searches for 30 seconds read the clusters.
Only document namespaces read a coded copy this way: every other class takes the exact
path.

`LOOM_VECTOR_GRAPH_FALLBACK` is the deployment's fallback. A namespace admin sets one for
a namespace, which wins and stays: a set takes `copy` or `exact`, so from then on the
namespace keeps its own choice and no longer follows a change of the deployment setting.
A set of the fallback alone prints only its cost, or that the cost could not be read:

```bash
loom knowledge vector-search set --fallback exact --namespace docs           # dry run: prints what it costs
loom knowledge vector-search set --fallback exact --namespace docs --apply
```

```text
Dry run: nothing changed. documents whole namespace: fallback exact.
When the graph cannot serve, the exact scan: 12% of 0.5 searches a second, 0.25 CPU seconds each, 0.015 CPU seconds a second (measured).
Pass --apply to set it.
```

Over the API, `knowledge.vector_search_set` takes `fallback` (`copy` or `exact`) beside
`method` or alone; the CLI's method argument may be left out the same way. A set of the
fallback alone answers the dry run of the method the namespace holds, plus
`dry_run.fallback_cost`, and writes the namespace's fallback alone: no method or build
row, so a `failed` build is not started again. `changed` is true when the call changed
the method or the fallback. The cost names the share of the namespace's searches of the
last day the fallback answered (those whose `loom.agent_events` row carries
`out_vector_fallback`: each search a graph of the namespace did not serve, for any
reason but brute force, notes why), their rate, the CPU one search through the fallback
takes and the product of the three, CPU seconds a second. The CPU is an estimate from the
namespace's live rows and their width at a provisional scan rate: a codes-first read
ranks a sixteenth of the bytes, and a read of the clusters only the rows its probes hold,
as many probes as the clusters' recall check settled on, and the rows of no cluster
yet.
`source` is `estimated` while the last day holds fewer than 100 searches, `measured`
after. The dashboard's change dialog offers "When the graph cannot serve" (Coded copy or
Exact scan) beside `hnsw` and shows the cost line before Confirm. Its row names the
fallback under the method, and `loom knowledge vector-search status` prints
`fallback copy` or `fallback exact` on the documents scope's line; both show it while the
namespace's method is `hnsw`, its own or the documents default, the one method it
applies to. The status field is `fallback`, which a namespace set to another method also
answers and may be set ahead of a change to `hnsw`.

A set is refused with 422 `nothing_to_set` when it names neither a method nor a
fallback, and with 422 `fallback_not_offered` when it names a fallback for any class but
documents. A server a release behind does not take `fallback`: it names it in
`ignored_args`, and the CLI and the dashboard send no change.

### A large namespace has its coded copy clustered

A namespace whose graph is asked for (set to `hnsw`, or following the documents default
once an [automatic build](#automatic-graph-builds) or a set of the default asked for its
graph) and whose coded copy holds at least `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS` live
rows, as the copy's daily count records them, has that copy clustered, so that once the
clusters pass their recall check a search its graph cannot serve reads the nearest
clusters and never every row. The index build clusters the copy beside the graph, as it
clusters a namespace set to `ivf` ([below](#namespaces-read-through-clusters)), in the
same build slots: it begins once the copy's daily count reaches the threshold, and it
trains on the rows the copy holds when it begins, however few the deletes since that
count left. Queued clusters builds take freed slots oldest first, beside the `ivf`
builds. Once clustered, the copy's writes file each new row into its cluster, and the
clusters' upkeep (re-centring after an erasure, splits, the fresh tier) is the same as
for a namespace set to `ivf`. A namespace below the threshold serves its graph once it
is ready; its copy is read whole, as one cluster, which ranks as the exact path does.

A graph that serves when its namespace's first clusters build is queued, such as a
serving graph whose namespace grows past the threshold, keeps serving until those
clusters are verified, through every later reset and rebuild (an erasure, an embedding
model change, a restore); until then a search it cannot serve reads the whole copy.
Holding a graph that served would make every search of the namespace a scan of its
whole copy, and each erasure begins the clusters build again. A graph that never served
before its namespace's first clusters build was queued, such as one still being built
when the copy's daily count first reaches the threshold, waits for the clusters once
ready: the scan serves, a search names the namespace in `vector_index_skipped` with
reason `building`, and the status answers reason `copy_not_clustered` with the clusters
build's phase, progress, recall and `budget_limit`: `queued` with the bound that holds
it, `clustering` with the share of the copy moved into its clusters, `verifying`, or
`failed` with the recall its check found.

The build starts at the threshold, not before it: below the threshold a scan of the
whole copy meets the search latency bar, so a smaller copy is read whole, as one
cluster, with no recall check or upkeep, and a copy just past it costs a scan near that
bar until its clusters are verified. Each clusters build takes a slot of
`LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT` and of `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG`;
it trains, moves every copy row into its cluster in batches of at most 4,096 rows and
4,194,304 vector values (4,096 rows up to 1,024 dimensions, 1,365 at 3,072), about 540
batches for the default threshold's 2.2 million rows at 1,024 dimensions and 1,600 at
3,072, and checks recall; a failed check leaves the copy unclustered for a day before
the build begins again. A deployment with many such namespaces can raise both bounds so
their clusters build side by side and their fallbacks stop reading whole copies sooner
([rolling upgrades](../architecture/rolling-upgrades.md)).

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
ends. A dry run of `hnsw` in such a namespace warns `index_rows_expire` with the window,
twice `merge_with_ttl_timeout` and the audit period. Under the Postgres authority a
namespace's `retention_days` leaves its chunks and their index rows alone, as it leaves
the documents; `LOOM_RETENTION_CHUNKS_DAYS` still applies to both.

A build that began while a server that writes index rows without their chunk's time was
live is built again once none is, in a namespace whose chunks expire: until then its
rows may hold the time of their copy.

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

A graph's quantization is `b1` from 3,072 dimensions and `i8` below, unless its class
names another: `LOOM_VECTOR_HNSW_QUANTIZATION_<CLASS>` (`DOCUMENTS`, `MEMORY`, `CODE`,
`CONVERSATIONS`, `ENTITIES`, `TRACKER` or `OTHER`) takes `b1`, on a width that is a
multiple of 8, or `i8`. A class's graph tables are declared at it when the class's
first table is created and when the embeddings are rebuilt; a table created while the
class has another takes the quantization that one declares, so a graph table and the
staging table it fills from never differ. Set it before the first migration, or rebuild
the embeddings after a change. The budget prices each graph at the quantization its table
declares, so a change takes effect at the rebuild.

A set that queues a graph is refused (422) while the graph would pass the budget, or
`LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX` of it for the org, and the sentence names the
setting and the graph's own need, and no other namespace. Graphs grow as a namespace
does, so the build checks again once it has filled the index: past the budget or the
share it writes `held` and drops nothing. Writes keep copying into the held index; a
document namespace's searches read its fallback
([above](#what-a-search-reads-while-the-graph-cannot-serve)), and those of any other
class scan. A held rebuild of a worn index whose stamp was fresh keeps serving that
index's graph for an hour from the build's start, and its status still says the build is
held and names the setting. Each pass checks again, so the build
goes on once there is room and a build slot is free; while its graphs fit and no slot is
free, its row names the bound in flight. An
index that has been ready keeps its room and keeps serving when its graphs
grow past the budget; `loom.vector_index.budget_used_bytes` then passes
`loom.vector_index.budget_bytes`, and new builds are held until there is room. Each
index's pass weighs its builds against the other index's graphs as it read them when it
began, so the document and memory passes, which run apart, can together pass the budget
by the graphs one calls ready while the other runs; their next passes hold every new
build until there is room.

At most `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT` builds of an index that has never been
ready, or of a coded copy's clusters (a namespace's set to `ivf`, or of one whose graph
is asked for, [above](#a-large-namespace-has-its-coded-copy-clustered)), run at once,
and at most `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG` of them for one org, as each
index's pass counts them when it begins: the document and the memory index's passes run
apart, so each can take the last slot. The others wait `queued`, and the oldest takes
the next free slot. A rebuild of an index whose storage
holds copies of rows (a ready, held or failed index), after an erasure, a purge or a
worn index, takes no slot and is never queued: the copies of purged rows leave within
an audit period. The build's fill statements run at the `background` traffic class's
priority, below every read a request makes.

## Index tables and the part budget

ClickHouse builds a graph for each active part, and a search plans over the parts of the
table it reads, so the document index spreads over four index tables, `chunk_vectors`
and `chunk_vectors_2` to `chunk_vectors_4`, each kept within its part budget:
`LOOM_VECTOR_INDEX_PART_BUDGET` active parts, or half the table's `max_parts_in_total`
where that is less. ClickHouse refuses an insert into a table past `max_parts_in_total`,
so the budget leaves the other half to the parts that inserts make before merges join
them. A namespace's first build places its index
in the table, of the first `LOOM_VECTOR_INDEX_TABLES_PER_CLASS`, with the fewest active
parts under the budget, the first of those on a tie, and the namespace stays there: a
build begun again, the writes and the searches use that table, and the status names it
(`table`). An index with no `graph/documents` slot is in `chunk_vectors` until a build
begins for it from nothing, once it is turned off and dropped or once its failed build is
set to `hnsw` again: that build places it like a new one. While a
server below this release is live, every first build is placed in `chunk_vectors` and
none is held for the part budget: such a server reads, writes and erases that table
alone.

With every table offered at its budget, a first build is held before it starts, under
`vector_index_part_budget`, and a set to `hnsw` is refused with 409 `not_eligible` and a
sentence that names the budget and its bound: the setting, or, when every table's budget
is under the setting, half the tables' `max_parts_in_total`, which raising the setting
does not change. While
`LOOM_VECTOR_INDEX_PARTS_PER_ORG_MAX` is below 1, an org whose partitions hold that
share of the budget in every table with room is held and refused the same way, under its
own name. A held namespace's searches read its fallback
([above](#what-a-search-reads-while-the-graph-cannot-serve)), each pass checks again,
and no write is ever refused for the part budget: inserts go on while every table is at
it, and copy no index row until the build begins, so a held build adds no part to any
table. An index that is placed keeps its table and keeps serving past the budget. Each
table's active parts and part budget are exported as `loom.vector_index.parts` and
`loom.vector_index.part_budget`, both by `table`, and
[`LoomVectorIndexBudget`](../operations/alerts.md#loomvectorindexbudget) fires when one
holds 80% of its own budget or more for 15 minutes; a table that crosses 80% is also
logged once by the build.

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
| `hnsw`        | A graph index. Every class.                                                                                                                                    |
| `ivf`         | A codes-first scan of the coded copy's clusters nearest the query. Documents and memory.                                                                       |

A document search reads the documents default: a namespace keeps the method its row
stores, a stored `brute_force` read as the class's scan (`codes_first` on a coded
column, else `exact`), and one with no row takes the default, `exact` and `codes_first`
each ranked by its own scan, from its coded copy ([below](#searches-read-the-copy)).
Clusters are built only for a namespace whose row stores `ivf`, and a graph for one
whose row stores `hnsw` or whose default `hnsw` was asked for past the graph minimum or
by a set of `default` over another method
([automatic graph builds](#automatic-graph-builds)); any other namespace is ranked by
the class's scan. A memory search ranks a scope with no memory `method` row by the
memory default, and so does a write's conflict check candidate read: `exact` keeps the
fact statement off the codes, `hnsw` is ranked by the scan, since a graph is built only
for a memory scope whose own `method` row, or with none the namespace-wide one, says
`hnsw`, and `ivf` is ranked by the scan unless such a row of the other scope says `ivf`:
clusters are built only for such a namespace, and they hold both scopes' rows, so the
scope reads them once they are ready
([memory scopes](../architecture/vector-index-methods.md#memory-scopes)).
A code, conversation or session-digest search, an entity boost, a tracker similarity
read and a category search each rank a namespace with no `method` row of their class by
the class's default, and an `hnsw` default by the class's scan, since a graph is built
only for a namespace whose own `method` row says `hnsw`
([the class graph tables](../architecture/clickhouse.md#the-class-graph-tables)). A set
of `hnsw` for one of these classes writes that row, after a dry run priced the graph by
the class's rows in the namespace; a code branch is named `<repository>@<branch>`
(`loom knowledge vector-search set hnsw --class code --namespace acme/webapp@main`). A
default is changed by a platform administrator (`/v1/admin/settings.set`; an org admin
is refused with a sentence that names it a platform setting), and a method this release
does not serve for the class is refused.

A namespace whose stored method is `ivf` is read through its clusters
([below](#namespaces-read-through-clusters)). A later release can store a method this
one does not serve. This release ranks a namespace whose stored method it does not serve
by the class's scan, so while a fleet runs both releases a search returns the same rows
from either. A set to `brute_force` over such a stored method writes the class's scan.
The documents default `ivf` and the memory default `hnsw` or `ivf` are refused while a
server below this release is live.

## Namespaces the upgrade kept on their scan

A namespace that held chunks before the deployment applied the staging tables' migration
(`444_vector_staging_tables.sql`) was searched by a scan. Once every live server runs
that migration, the index worker writes each such namespace with no method row one that
keeps it on the compressed scan (`codes_first`), and begins no build: its status reads
source `upgrade`. A namespace whose method was set keeps it, a stored `brute_force`
included, and one created since follows the class default. Access mirrors, code stores
and derived rows are left as they are. The worker does this once per organization, and
for one that kept a namespace the audit log records `vector_index.upgrade_kept`, with the
namespaces kept (`kept`) and those of them holding at least
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` live chunks (`past_min`).

While such a namespace holds that many chunks and the documents default is `hnsw` or
`ivf`, its status warns `kept_by_upgrade`:

```text
Kept on compressed scan by the upgrade although past the minimum size; choose the class default (HNSW) to adopt it.
```

A set of `default` makes the namespace follow the class default, as one created since
does, and a set of any method, the scan it holds included, makes the method the admin's:
the source is `default` or `override`, and the warning leaves.

```bash
loom knowledge vector-search set default --namespace docs --apply
```

## The coded copy

Each document chunk of the serving model that carries a vector has a row in
`loom.chunk_ivf`, a narrow copy of its vector under the Quantized codec, beside its key,
identity, labels and hidden flag. Once every server process of every deployment runs a
release with migration 441, that row is where the vector is stored: a write keeps in
`loom.chunks` the vector of an access mirror's and a derived shadow's chunks alone. A
shadow's chunks take copy rows too, in their label sets, once every live process runs
migration 508 ([the shadow's
copy](../architecture/vector-index-methods.md#the-shadows-copy)). A write stores the
copy row first, and a write whose copy row cannot be stored stores nothing and answers a
retryable 503 (`BACKEND_UNAVAILABLE`), as does a write to a shadow while the servers'
versions cannot be read. Deletes, purges, erasure and the chunks' retention remove the
copy rows with their chunks
([the coded copy](../architecture/clickhouse.md#the-coded-copy-of-document-vectors)).

## Searches read the copy

A search scores the vectors of every namespace but a readable derived shadow in their
copy rows, codes first where the copy's column is coded, and reads only the hits' rows
from `loom.chunks`; a readable shadow is scored beside, at the precision of the shadow's
own method, from its copy rows within the label sets the caller holds there once its
copy is filled, else from its chunks, and the lists merge by distance, while an access
mirror's per-item read ranks its chunks' own vectors
([reads of a chunk's vector](../architecture/clickhouse.md#reads-of-a-chunks-vector)).
A shadow's method is the scope `derived` of its target, whatever its target's method: by
default the coded copy's scan, `codes_first` where the copy is coded, and full precision
where the shadow's method is `exact` or the request asks for brute force
([derived shadows](../architecture/vector-index-methods.md#derived-shadows)). Set to
`ivf`, a documents shadow is read through clusters trained within each of its label
sets, once their recall is checked, in the same key ranges
([the shadow's clusters](../architecture/vector-index-methods.md#the-shadows-clusters)).
A namespace whose method is `ivf` is read through the copy's clusters
([below](#namespaces-read-through-clusters)). One that a search ranks by a scan (its
method or the documents default is `exact` or `codes_first`, the default is `hnsw` or
`ivf` and the namespace has no method row, or its `hnsw` index is not built) is read
whole from its copy, codes first, or at full precision where its scan is `exact`;
`vector_methods` still names it `brute_force`, and `coverage.legs[].vector` names the
copy's scan, while the copies one search reads this way hold no more rows together than
`LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`, the rows a clustered read's probes are cut to
under the same time limit, taken in the order the request names the namespaces. Each
namespace's live chunk rows of the serving model, which every write copies first, are
counted once a day by the `knowledge_vector_index` worker, and at once by an embedding
rebuild's publication. The scan ranks the rest, from their copy rows too, codes first or
at full precision as the scan reads, under the request's filters: a namespace not yet
counted, and every namespace of a search with a filter other than the one that keeps the
shared documents, a read at a past time, one that asks for hidden chunks or for brute
force, or one that asks for a page past the candidate bound, and a namespace with a
withheld source. The read of the copy applies the caller's label scope before it ranks,
so a namespace whose rows the caller may not read is still scored in its copy. A search
whose whole read of a copy fails or comes back short is answered by the scan, and so is
each search of that namespace in the next 30 seconds; each names it in
`vector_index_skipped` with `failed`.

The documents class's `vector_copy` block holds the copy's `state`, `ready`, the
namespace's live chunk rows of the serving model as `copied` and `total` (a chunk past
its expiry among them until its TTL merge), `progress` 100, and `started_at` and
`ready_at` from the namespace's copy row. A derived shadow and a namespace with no live
chunk have no block. The command and the dashboard print it as `Vector copy: ready`.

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
admin, the band of the coded copy's partitions the namespace shares. `generation`,
`clusters`, `fresh_rows` and `recentre_due` are read at each call, while `configured`,
`serving` and `phase` are the answering replica's state, which it reads again within
about 30 seconds, as a search does: for that long after a generation is served, an
answer can hold the new `generation` beside the earlier `phase`. The command prints the
clusters on the scope's line, and under it one line of what they hold, with `upkeep due`
while `recentre_due` holds; the dashboard shows that line in the same words:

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
keeps an erased vector. An erasure also deletes the centroids an earlier release's copy
back-fill trained and no search uses yet for any other namespace it touched, whose copy
is then read as one cluster; an erasure of a namespace deletes its centroids
([clusters of the coded copy](../architecture/clickhouse.md#clusters-of-the-coded-copy)).

## Warm and cold reads

The documents leg of a `knowledge.search` or `search.query` answer names how its vector
reads ran in `coverage.legs[].tier`: `cold` when one of the statements that ranked it
took `LOOM_VECTOR_COLD_READ_MS` (150) or more of ClickHouse's time, or a namespace read
its scan because its graph was cold ([warm-up](#warm-up-and-fallback)), `warm` when
neither held. The field is absent when the search ran no vector read, as in
`search_mode: "lexical"`. A read whose vectors are not in the page cache or the vector
index cache reads them from disk, and a warm read of a large scan can take as long; set
the setting above the warm reads' slowest time on your largest namespaces.

```json
{ "leg": "knowledge", "state": "searched", "hits": 10, "tier": "warm" }
```

Every vector-ranked read sends `merge_tree_min_rows_for_concurrent_read` from
`LOOM_VECTOR_SCAN_CONCURRENT_READ_MIN_ROWS` (1024), so a scan of a namespace or a scope
smaller than ClickHouse's default of 163,840 rows reads on several threads. It returns
the same rows, except among rows tied on distance at its cut, where the split between the
threads decides which it keeps ([where there is a vector
index](../architecture/clickhouse.md#where-there-is-a-vector-index-and-why-not-elsewhere)).

## Threshold reports

A scan slows as its scope grows, and a graph stops paying for itself when most of its
reads are filtered. Every five minutes a background worker, the vector method watch,
measures each vector scope against the threshold of the method it serves and lists the
scopes that come near it. It never changes a method: an administrator reads the list and
decides.

A scope is a namespace's documents, one memory scope (`private`, `shared` or `chunks`), a
namespace's rows of another vector class, a mirror of documents (listed under the
namespace that owns it, with scope `mirror`) or a derived shadow (listed under its
target, with scope `derived`). A namespace's documents count the rows of the serving
embedding model alone, the only ones its scan reads. Its share is that of the method it
serves now:

- `exact`: its rows over the exact-scan threshold of its class;
- `codes_first`: its rows over the scan threshold of its class;
- `ivf`: the rows of the clusters a read probes (its rows over its clusters, times the
  probes its generation's reads take) over the scan threshold of its class, or its
  clusters over the router's cap of 32,768 (binding `ivf_clusters`), the larger; a
  coded copy not yet clustered reads whole;
- `hnsw`: the largest of its graph's loaded bytes over the org's share of the vector
  index memory budget, its active parts over the part budget, and its rebuild time over
  22 hours.

The `private` memory scope, below the report share, reads its write-time conflict check's
p95 over 200 ms instead when that is larger: `binding` says which term binds. A scope is
listed (`report`) at `LOOM_VECTOR_METHOD_REPORT_SHARE` of its threshold, reads `over` at
`LOOM_VECTOR_METHOD_CHECK_SHARE`, and leaves the list only below
`LOOM_VECTOR_METHOD_CLEAR_SHARE`, so a scope near one share does not flap.

A built graph is reported as not helping when it had at least 100 reads in the last hour,
of which `LOOM_VECTOR_METHOD_NOT_HELPING_SHARE` or more were filtered, key-range or
version-resolved past what the graph serves (sent to the scan, or left short by their
filters), or when its rows fall below half the index minimum. The `chunks` memory
scope's graph is never reported so: it is built while either memory scope asks for a
graph, and only a set of those scopes changes it. It stays reported while its
rows are below the minimum or half that share of its reads are filtered. A read the graph
serves under its filters is not counted as filtered, nor is one the scan answered for
another reason, such as a failed graph read. On a scope a scan serves, every read under a
filter, a past record time or label removals the caller does not hold counts as
filtered. A read of the code, conversations, entities, tracker or other class counts as
filtered when its own terms narrow it or it spans scopes, and a conversation read under
one agent counts for its namespace, whose graph one build fills for every agent. A
namespace configured `hnsw` that never built its graph is never reported as not helping:
it serves the scan, as it should. Its searches can still be mostly filtered,
and a dry run of `hnsw` then warns `rarely_served`: a graph would serve few of them. A
scope the watch no longer measures (its rows are gone, or its org takes no work), or that
it finds clear, its graph helping and its searches not mostly filtered, leaves the list,
and its status, at once or two hours after its last finding.

Each entry gives the scope's rows, its share, the term that binds it, its projected p95
and CPU time per search at its read rate (measured over the last hour, a scope with fewer
than 100 reads counted at 100), its share of the deployment's scan CPU, and the served
methods other than the one serving it that would bring it back under the report share,
cheapest first (the scan, `hnsw`, then `ivf`), with the estimate of the first. `ivf` is
recommended past the scan threshold, where a build of the scope's coded copy trains
clusters, when a read of the scope's rows of those clusters, at `LOOM_VECTOR_IVF_PROBES`,
would bring it under the report share, and where the class serves `ivf` (documents and
memory). A memory scope's clusters are those of its namespace's one coded copy, which
holds the rows of both the `private` and the `shared` scope, so its `ivf` is weighed and
priced on them. A graph in place does not hold `ivf` back: a move to it keeps the graph
serving until its recall check passes. The scan an entry recommends is the scope's, the
one `brute_force` reads as: the class's, `codes_first`, or `exact` on a table whose vector
column carries no codec, and for a derived shadow its own, that of the table holding its
rows. So a documents `derived` entry with no `method` row is measured on `exact` against
the exact-scan threshold on an install whose `loom.chunks` column carries no codec, and
is not told the copy's `codes_first`, which a shadow does not read, nor a graph, which
the scope refuses. It is told `ivf` once one of the shadow's label sets holds the scan
threshold, since each set clusters on its own rows alone, priced on those sets' clusters
beside the sets read whole. A memory `derived` entry is judged by its target's rows of
the scope, which hold the method of both the shadow's memory scopes, and is told `ivf`
the same way, priced on the rows each label set takes once its build copies them, a
value row and a key row of each live memory. A graph that is not helping and whose
threshold is clear is told that scan, since most of its reads scan already. A namespace
whose `hnsw` or `ivf` is the
class default serves the scan until that graph or those clusters are built, so it is
measured on the scan, and its entry recommends that method while a set of it would
queue their build: no build reads a default `ivf`, and a document namespace's default
graph is queued by the index build once the namespace passes
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`. While the configured method does not serve
yet and a set of it would queue nothing, so changes nothing, the entry names its phase
in `pending_build` in place of a recommendation: while the graph waits, builds or is
held, whether a set or the index build asked for it, while it waits for its coded copy's
clusters, while clusters wait to be built or are being built, a memory scope's included
whose namespace's copy the other memory scope's set asked for, or while a move to a scan
or to clusters waits for its recall check (`moving`, the method it moves from serving
meanwhile).
A failed build or move is judged as any other, since a set starts it again. A memory
scope is recommended the graph a set of that scope builds, a graph of its own, and names
its build's phase the same way. While neither memory scope asks for a graph, that set
also builds the namespace's chunk graph, which the `chunks` scope reads, so the entry's
estimate and its weighing against the budget count both graphs. A namespace's rows of
the code, conversations, entities, tracker or other class are recommended the graph of
their class.

No entry recommends `hnsw` or `ivf` where `knowledge.vector_search_set` refuses it; the
entry names the refusal in `graph_refused` instead, the graph's first: `indexes_off`
(every vector index turned off by a `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` of 0),
`fleet_upgrading` (a process below the migration the set waits for),
`clickhouse_release` (a ClickHouse release below Loom's floor, or one that cannot be
read; this refuses a graph alone), `part_budget` (a document namespace whose index a
set would place anew while every index table offered is at its part budget or the org's
share of it, or their parts cannot be read, as
[the part budget](#index-tables-and-the-part-budget) refuses it; this refuses a graph
alone) or `memory_budget` (the graph, or the `ivf` router of
the clusters it would train, past the vector index memory budget or the org's share of
it, beside the graphs already held, as the set weighs it: a namespace's documents by
their live chunks not past their expiry, a memory scope's graph by the rows its build
copies, with the chunk graph's where the set builds that too, its clusters by the rows of
both memory scopes, and its rows of another class by the rows their build copies).
Whether a graph would help weighs its own modelled bytes against the org's share of the
budget, and with every index turned off its rebuild time alone. A mirror's method is
fixed, so its entry recommends nothing. The `chunks` memory scope follows the `private`
and `shared` scopes, so its entry recommends nothing either and says to set those: it is
measured on what it serves, the namespace's chunk graph, the clusters of its chunk copy
or the scan of its chunks, at the read rate of the chunk leg of each memory search. A
namespace's mirrors are one entry, the most pressing of theirs. The list is ranked by
scan CPU share, then share.

Where to read it:

- the **Index methods** tab of the dashboard's **Health** page, for an org admin (a
  platform admin can read every org at once), each row of the current org linked to the
  Vector search settings that change it, and, for an admin of the namespace, the
  namespace section of the same page;
- `loom knowledge vector-search report` (`--every-org` for a platform admin, `--all` for
  every page, `--json`);
- every org's list, for a platform admin, on `POST /v1/admin/vector_search.report`, which
  takes the op's body and leaves out the orgs that refuse the caller, each restricted
  namespace it cannot read, each repository its reach does not cover (in another org, one
  no [platform grant](../guides/tokens-and-grants.md#platform-grants) admits it to) and
  each namespace whose default label it does not hold, and answers 503 when an org's
  restricted set, repository registry or label state cannot be read; the op answers one
  org's, refuses a call that names none, and names this route in its role refusal;
- `loom doctor --capacity --check` (`--capacity-org <org>` for one org's scopes), which
  fails while a scope reads `over`, while the watch's state cannot be read or its stores
  are not the deployment's (checked as the capacity read checks them), or when the watch
  has not completed a pass in 15 minutes, and warns while one is past its report share;
- `knowledge.vector_search_status`, whose scopes each carry what the watch found of them
  in `threshold` for an admin of the namespace;
- the incidents `vector_method_threshold` and `vector_method_not_helping`
  ([`ops.incidents`](../reference/operations/ops.md#opsincidents)), at most one per kind
  and severity, each naming the scope that takes the most scan CPU and how many more
  share it, for an org admin, and the alerts
  [`LoomVectorMethodThreshold`](../operations/alerts.md#loomvectormethodthreshold) and
  [`LoomVectorMethodNotHelping`](../operations/alerts.md#loomvectormethodnothelping),
  from the gauges `loom.vector.threshold_share`, `loom.vector.scope_rows` and
  `loom.vector.not_helping_scopes`
  ([telemetry](observability/telemetry.md)).

The op lists no scope of a namespace its caller cannot read: a restricted one hidden from
it, a repository its reach does not cover (an org admin reads a repository only through its
claim, a grant or the repository's org-wide readability) or one whose default label it does
not hold, which the gate answers as missing. A label state or a repository registry that
cannot be read answers 503, and a restricted set that cannot be read answers no entry with
`knowledge: restricted_unread` in `degraded`.

## Settings

All are live settings ([configuration](../reference/configuration.md)).

| Setting                                      | Default       | Meaning                                                                                                                                                                                                                                                   |
| -------------------------------------------- | ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES`      | unset         | The bytes of each replica's vector index cache every graph may take, counted as loaded. Unset: 80% of the cache. `0` turns every index off.                                                                                                               |
| `LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX`     | `1.0`         | The share of the budget one org's graphs may take; past it only that org's builds are held.                                                                                                                                                               |
| `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT`         | `2`           | Builds of an index that has never been ready, or of a coded copy's clusters, running at once in the deployment; the others wait `queued`.                                                                                                                 |
| `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG` | `1`           | Of those, builds of one org at once.                                                                                                                                                                                                                      |
| `LOOM_VECTOR_INDEX_PART_BUDGET`              | `2500`        | The active parts one index table may take before no new index is placed in it, at most half the table's `max_parts_in_total`. A clustered namespace takes 8 partitions of the coded copy of its own only within it.                                       |
| `LOOM_VECTOR_INDEX_TABLES_PER_CLASS`         | `4`           | The index tables of a class a new index may be placed in, the first ones, 1 to 4. An index keeps the table it was placed in.                                                                                                                              |
| `LOOM_VECTOR_INDEX_PARTS_PER_ORG_MAX`        | `1.0`         | The share of the part budget one org's partitions may hold in a table a new index of the org is placed in.                                                                                                                                                |
| `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`     | `200000`      | The live chunks from which a graph pays off; a dry run of `hnsw` below it warns, and past it a namespace that follows the default `hnsw` gets its graph ([above](#automatic-graph-builds)).                                                               |
| `LOOM_VECTOR_METHOD_DEFAULT_DOCUMENTS`       | `hnsw`        | The default method of the documents class: `exact`, `codes_first`, `hnsw` or `ivf`.                                                                                                                                                                       |
| `LOOM_VECTOR_METHOD_DEFAULT_MEMORY`          | `codes_first` | The default method of the memory class: `exact`, `codes_first`, `hnsw` or `ivf`.                                                                                                                                                                          |
| `LOOM_VECTOR_METHOD_DEFAULT_<CLASS>`         | `codes_first` | The default method of each other class (`CODE`, `CONVERSATIONS`, `ENTITIES`, `TRACKER`, `OTHER`): `exact`, `codes_first` or `hnsw`.                                                                                                                       |
| `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`     | `2200000`     | The rows of one namespace past which a `codes_first` scan of it no longer meets the search latency bar, its coded copy is clustered, the rows a clustered read's probes are cut to, and the most rows of the copies one search reads whole.               |
| `LOOM_VECTOR_METHOD_THRESHOLD_MEMORY`        | `1070000`     | The rows of one memory scope past which a `codes_first` scan of it no longer meets the search latency bar, and of one namespace past which its coded copy of memories or of memory chunks is clustered and the rows a clustered read's probes are cut to. |
| `LOOM_VECTOR_METHOD_THRESHOLD_<CLASS>`       | `1070000`     | The rows of one scope of each other class (`CODE`, `CONVERSATIONS`, `ENTITIES`, `TRACKER`, `OTHER`) past which a `codes_first` scan of it no longer meets the search latency bar.                                                                         |
| `LOOM_VECTOR_METHOD_THRESHOLD_EXACT_<CLASS>` | `300000`      | The rows of one scope past which an `exact` scan of it no longer meets the search latency bar; `160000` for every class but documents.                                                                                                                    |
| `LOOM_VECTOR_METHOD_NOT_HELPING_SHARE`       | `0.5`         | The share of a graph's reads, filtered, key-range or version-resolved, past which the graph is reported as not helping.                                                                                                                                   |
| `LOOM_VECTOR_HNSW_EF_SEARCH`                 | `256`         | The graph's candidate list while a search reads it, at least the candidates the read asks for.                                                                                                                                                            |
| `LOOM_VECTOR_HNSW_RESCORE_MULTIPLIER`        | `8.0`         | The candidates a graph or clustered read asks for per row of its page, at least 60, each rescored at full precision.                                                                                                                                      |
| `LOOM_VECTOR_FILTER_POSTFILTER_MIN_SHARE`    | `0.3`         | The share of a namespace's rows a search's filters, or the caller's label removals, must keep for the index to serve it.                                                                                                                                  |
| `LOOM_VECTOR_FILTER_FETCH_MULTIPLIER`        | `10.0`        | How many times its candidates a filtered index read asks for.                                                                                                                                                                                             |
| `LOOM_VECTOR_INDEX_CANDIDATE_CEILING`        | `1000`        | The most candidates a graph read asks for; a search that needs more is ranked by the scan, and reads no clusters or coded copy either.                                                                                                                    |
| `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS`          | `1000`        | The milliseconds a search's graph read may take, 100 to 5,000; a slower read is answered by the scan ([warm-up](#warm-up-and-fallback)).                                                                                                                  |
| `LOOM_VECTOR_GRAPH_FALLBACK`                 | `copy`        | What a document namespace whose graph is asked for reads while that graph cannot serve: `copy` or `exact`; a namespace's own choice wins ([fallback](#what-a-search-reads-while-the-graph-cannot-serve)).                                                 |
| `LOOM_VECTOR_IVF_PROBES`                     | `64`          | Clusters a clustered read probes besides the fresh tier, unless its build's recall check raised them.                                                                                                                                                     |
| `LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS`        | `10000`       | The rows a cluster is trained to hold.                                                                                                                                                                                                                    |
| `LOOM_VECTOR_IVF_CODES_MULTIPLIER`           | `50`          | Codes a clustered read rescores, as a multiple of its candidates, unless its build's recall check raised it.                                                                                                                                              |
| `LOOM_VECTOR_SCAN_CONCURRENT_READ_MIN_ROWS`  | `1024`        | Rows below which ClickHouse reads a range on one thread, sent on every vector-ranked read. `0` sends nothing, so ClickHouse's default applies.                                                                                                            |
| `LOOM_VECTOR_COLD_READ_MS`                   | `150`         | Milliseconds of server time at which one statement of the vector or literal leg makes the leg's `tier` `cold`.                                                                                                                                            |

With the budget at `0`, no server writes an index row or reads an index, a namespace
set to `ivf` included: the scan serves it, and the status names `disabled` on every
scope of any class whose method is a graph or clusters. A set of
`hnsw` or `ivf` is refused (`budget_exceeded`, the sentence says indexes are switched
off), and the index builds drop every index's storage about 90 seconds after they
read the setting. The chosen methods stay: with the budget unset or above `0` again
each index is built from nothing. What ClickHouse must be given for the index is in
[deployment](../operations/deployment.md#document-vector-index).

The thresholds, the codes-first shortlist multiplier, the graph's search and filter
settings and quantization, the probe-list settings, the part budget, the index minimum
and the scans' concurrent-read threshold can be measured for a deployment's capacity
class and stored as these settings by the documents class run
([class run](../benchmarks/results.md#class-run)).

Three more settings set the report's shares of a threshold:
`LOOM_VECTOR_METHOD_REPORT_SHARE` (`0.8`), `LOOM_VECTOR_METHOD_CHECK_SHARE` (`1.0`) and
`LOOM_VECTOR_METHOD_CLEAR_SHARE` (`0.5`). Each can be changed live, and a change is taken
only while the clear share stays below the report share, which must not exceed the check
share.

## Where to use it

Where a person or a program reaches each operation of this page that is not served the
same way everywhere: the dashboard, the command line and MCP. HTTP and the five SDKs serve
every operation.

- `knowledge.vector_search_report`
  ([reference](../reference/operations/knowledge.md#knowledgevector_search_report)): an
  org admin reads it on the Index methods tab of the dashboard's Health page, and with
  `loom knowledge vector-search report` or `loom call knowledge.vector_search_report`. It
  is not served over MCP.
