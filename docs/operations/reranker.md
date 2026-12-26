# Reranker operations

Size and configure a reranker for knowledge search: which model fits a CPU node, how many
hits it reads, and how long a search waits for it. Needs an endpoint in
`LOOM_RERANK_ENDPOINTS_JSON`.

## How a search reranks

A `knowledge.search` call, and each knowledge section of a `search.query`, sends its fused
head to the reranker: the first `LOOM_KNOWLEDGE_SEARCH_RERANK_TOP` hits, in one batch
sorted by length, each cut to `LOOM_KNOWLEDGE_SEARCH_RERANK_EXCERPT_CHARS` characters of
its context and text ([knowledge search](../features/knowledge.md#searching),
[unified search](../features/unified-search.md#reranking-the-knowledge-section)). Hits the
query's literal identifier matched lead the page and are not sent, and fewer than two hits
make no call. Only hits the caller may read are sent. Past the timeout or on an error the search
serves the fused order, and the knowledge leg's coverage says `rerank: skipped` with its
reason. Loom runs no model behind an endpoint: you serve one in the common shape, which
takes `{"query", "documents", "top_n"}` and answers
`{"results": [{"index", "relevance_score"}]}`.

## CPU profile

### Measured CPU profile

| Model                                             | Parameters | Precision | Cores | Placement | Head | Concurrency | Queries | p50 ms | p95 ms | Pairs/s | Timeout s |
| ------------------------------------------------- | ---------- | --------- | ----- | --------- | ---- | ----------- | ------- | ------ | ------ | ------- | --------- |
| small English cross-encoder (default CPU profile) | 22M        | int8      | 16    | dedicated | 20   | 1           |         |        |        |         |           |
| small English cross-encoder (default CPU profile) | 22M        | int8      | 16    | dedicated | 30   | 1           |         |        |        |         |           |
| small English cross-encoder (default CPU profile) | 22M        | int8      | 16    | dedicated | 40   | 1           |         |        |        |         |           |
| small English cross-encoder (default CPU profile) | 22M        | int8      | 8     | dedicated | 30   | 1           |         |        |        |         |           |
| small English cross-encoder (default CPU profile) | 22M        | int8      | 4     | dedicated | 30   | 1           |         |        |        |         |           |
| small English cross-encoder (default CPU profile) | 22M        | int8      | 16    | shared    | 30   | 1           |         |        |        |         |           |
| small English cross-encoder (default CPU profile) | 22M        | int8      | 16    | dedicated | 30   | 4           |         |        |        |         |           |
| multilingual cross-encoder                        | 280M       | int8      | 16    | dedicated | 30   | 1           |         |        |        |         |           |
| multilingual cross-encoder                        | 280M       | int8      | 8     | dedicated | 30   | 1           |         |        |        |         |           |
| large multilingual cross-encoder                  | 570M       | int8      | 16    | dedicated | 30   | 1           |         |        |        |         |           |

Cores is the endpoint's CPU limit. Placement `dedicated` means no other load ran on the
endpoint's node during the measured calls; `shared` means it ran beside ClickHouse under
search load. Concurrency is the calls in flight at once. Pairs/s is the head times the
calls, over the wall seconds of the measured calls. Timeout s is 1.5 × p95, rounded up to
10 ms.

Each row comes from a `bench/rerank_profile.py` run on a Loom server node, which prints a
row per head: the endpoint held to the row's cores by its container's CPU limit, each
excerpt built by the search's own function from what a real hit serves (its title,
breadcrumb and text, without the document description) and cut at
`LOOM_KNOWLEDGE_SEARCH_RERANK_EXCERPT_CHARS` (800), at least 100 queries after warm-up,
and p95 by nearest rank. Compare the `shared` row with the `dedicated` row of the same
model, head and cores: contention beside ClickHouse is the realistic case, so size from a
shared row when the endpoint shares its node.

### Head rule

Choose the head from the budget a search gives the rerank: head ≤ budget × pairs per
second, from the row of your model and cores at concurrency 1. A head also stays at or
below the index bound: head ≤ 41 keeps the vector leg on its index read, because the legs
fetch 3 rows for each head row and the index read asks for
`LOOM_VECTOR_HNSW_RESCORE_MULTIPLIER` (8) candidates for each, at most
`LOOM_VECTOR_INDEX_CANDIDATE_CEILING` (1,000); either setting moves the bound. Past it the
leg scans (`page_size` in
[document vector search](../features/document-vector-search.md#read-the-status)), and the
server logs the head once. `LOOM_KNOWLEDGE_SEARCH_RERANK_TOP` is 30. The harness prints
the head its `--budget-s` (1 s by default) allows at each row's rate as `budget_head`, and
records that budget as `budget_s`.

### Timeout rule

Set each endpoint's `timeout_s` in `LOOM_RERANK_ENDPOINT_OPTIONS_JSON` to 1.5 × p95
measured at the configured head and model, at the concurrency your searches reach. An
endpoint with no `timeout_s` waits `LOOM_KNOWLEDGE_SEARCH_RERANK_TIMEOUT_S` (8 s), as the
builtin rerankers do, so a remote endpoint keeps reranking. The timeout fires on Loom's
side: the endpoint keeps computing the batch it started, so size its workers for the
search rate and give it a request deadline of its own. A timeout longer than what a
`search.query` section has left never fires, because the section stops the call before
its cut and serves the fused order.

### Larger models

The head and timeout rules apply to the 280M and 570M rows as they do to the default
class: when a class's Timeout s at head 30 is longer than your searches can give the
rerank, lower its head by the head rule, or serve the model on a GPU or on a remote
endpoint of the common shape.

## Configure an endpoint

Two live settings add an endpoint with no restart: the URL map with one entry, then its
options, with `timeout_s` from the Timeout s of your model's row:

```bash
loom settings set rerank_endpoints_json '{"cpu-small": "https://reranker:8443/rerank"}'
loom settings set rerank_endpoint_options_json '{"cpu-small": {"shape": "common"}}'
```

The URL carries no credential, query or fragment, which Loom refuses. An endpoint that
checks a token gets it from `LOOM_RERANK_ENDPOINT_TOKENS_JSON`, keyed by the endpoint's
URL (`{"https://reranker:8443/rerank": "<token>"}`), set in the environment with a restart
and sent as a bearer token. A plain-HTTP endpoint off loopback, or one without a token,
receives a restricted namespace's hits only once `LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED`
lists its host with a reason; otherwise the call is refused before it is sent and the
search keeps the fused order. The host also passes the outbound host check
(`LOOM_OUTBOUND_HOSTS_MODE`). A search then names the entry in `rerank`
(`loom call search.query rerank=cpu-small ...`).

## Measure your node

Run the harness from the node Loom's servers run on, so the network hop counts:

```bash
export LOOM_RERANK_PROFILE_URL=https://reranker:8443/rerank
export LOOM_RERANK_PROFILE_TOKEN='<token>'
PYTHONPATH=$PWD .venv/bin/python bench/rerank_profile.py --org dev --namespace docs \
  --queries queries.txt --label "small English cross-encoder" --params-m 22 \
  --precision int8 --cores 16 --placement dedicated --heads 20,30,40 --markdown
```

The harness cannot read the deployment's settings, so pass `--excerpt-chars` equal to the
deployment's `LOOM_KNOWLEDGE_SEARCH_RERANK_EXCERPT_CHARS` when it is not 800: a shorter
excerpt than your searches send gives a p95, and so a `timeout_s`, that is too low. The
JSON records the length as `excerpt_chars`.

The run sends real titles, breadcrumbs and text of `--namespace` to the endpoint, and
does not know whether the namespace is restricted. So it refuses an endpoint off loopback
over plain HTTP or with no token in `LOOM_RERANK_PROFILE_TOKEN`, which a search refuses
for a restricted namespace's hits, unless `--allow-insecure` is given: give it only for a
namespace whose content may go there.

The run writes nothing and calls no LLM and no builtin reranker: only the endpoint under
test scores, and each fetch embeds its query with the deployment's embedder, once per
query. It prints one table row per head in this page's columns, and refuses fewer than
100 queries or any failed call. Its JSON records the `machine`, `cpu_count` and 1-minute
load, before and after the measured calls, of the node the harness runs on. When the
endpoint shares that node, the load of a `dedicated` row stays near the endpoint's own
cores; when the endpoint runs on another node, read that node's load there.

## Change the default reranker

`LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT` stays empty until a paired run shows the reranked
arm non-inferior to the fused arm on nDCG@10: the 95% paired bootstrap lower bound above
−3 points in every query class, each class at least 300 queries, judged by
`bench/retrieval_gate.py` (`pass`, `fail`, `unresolved` or `withheld`). Run it on your own
labelled questions and on a public set, ingested once
([document search](../benchmarks/running.md#document-search)):

```bash
PYTHONPATH=$PWD .venv/bin/python bench/beir_knowledge.py --data bench/datasets/beir/scifact \
  --namespace beir-scifact --phase search --param rerank=none --out /tmp/fused.json
PYTHONPATH=$PWD .venv/bin/python bench/beir_knowledge.py --data bench/datasets/beir/scifact \
  --namespace beir-scifact --phase search --param rerank=cpu-small --out /tmp/reranked.json
PYTHONPATH=$PWD .venv/bin/python bench/retrieval_gate.py /tmp/fused.json /tmp/reranked.json \
  --arm-field rerank
```

Any labelled set can be gated: a report in the shape `bench/beir_knowledge.py --out`
writes holds `instrument`, `params`, and `queries` rows with `id` and `metrics`, and
optionally `kind` (the query class; otherwise the report's dataset) and `cluster`. The
gate exits 0 only when every class passes
([the verdict](../benchmarks/methodology.md#the-verdict)).

## Skips and incidents

The reasons a skipped rerank names in coverage are listed under
[knowledge search](../features/knowledge.md#searching). An endpoint whose timed-out or
failed calls pass `LOOM_KNOWLEDGE_SEARCH_RERANK_SKIP_INCIDENT_SHARE` over 15 minutes raises
[LoomRerankSkipping](alerts.md#loomrerankskipping).

## Related

- [Knowledge search](../features/knowledge.md)
- [Unified search](../features/unified-search.md)
- [Document vector search](../features/document-vector-search.md)
- [Benchmark methodology](../benchmarks/methodology.md)
- [Configuration reference](../reference/configuration.md)
