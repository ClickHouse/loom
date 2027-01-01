# Debug a request

Loom tags everything one request does with the same id, so tracing a request is a join.
This page follows one request from its response headers to the component that decided
the answer. When the deployment itself is unhealthy, start from
[troubleshooting](../operations/troubleshooting.md); when a worker has not run, see
[worker status](../operations/monitoring.md#worker-status).

```mermaid
flowchart TD
    A["Response headers<br/>X-Request-Id, X-Trace-Id, Server-Timing"] --> B["loom.agent_events<br/>request_id"]
    B --> C["system.query_log<br/>log_comment = 'op request_id'"]
    B --> D["default.otel_traces<br/>loom.request_id"]
    B --> E["Langfuse trace metadata<br/>request_id"]
    B --> F["loom.audit_log<br/>writes only"]
    G["memory.search explain=true<br/>per-component scores"] -.-> B
```

## 1. Capture the request's ids

Every HTTP response carries:

| Header                            | Meaning                                                                                                                                                                                                                                            |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `X-Request-Id`                    | The request's id. Send your own (1 to 64 letters, digits, `.`, `_` or `-`) and Loom echoes it, so your log and Loom's rows share one key; any other value is replaced by a generated id.                                                           |
| `X-Trace-Id`                      | The OpenTelemetry trace id of the request's span tree.                                                                                                                                                                                             |
| `Server-Timing`                   | `app` measures the whole request, `handler` the handler and its audit write, and `provider` the wait for models and live sources. `ch` gives ClickHouse time, statement count and bytes read. `pg` gives pooled Postgres time and statement count. |
| `X-Loom-Hint`, `X-Loom-Hint-Code` | The mentor's hint for this call, when it has one; the SDKs log it.                                                                                                                                                                                 |

```bash
curl -si "$LOOM_BASE_URL/v1/memory.search" -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: dbg-0001' \
  -d '{"org":"acme","namespace":"support","agent":"bot","query":"refund window"}' \
  | grep -iE '^(x-request-id|x-trace-id|server-timing)'
```

Database counts are available to a request that can read the whole namespace and is not
[marked](../architecture/live-broker.md#marked-requests). Loom omits the database details if
the request finds a live mirror for [per-item
decisions](../architecture/decision-lineage.md#per-item-decisions) outside a private check
or a lookup such as `memory.get_by_id` clears the row's namespace to report a missing ID.
Loom also omits them for `audit.list` when the filters allow `memory.sensitive_read`, even
if the page is empty, always for `memory.change_requests`, `memory.change_request_decide`,
`memory.suggest_change` and `namespace.worklist` when it counts the `change_request` kind,
which read asks the caller may not be shown, for `memory.list` with `instruction_state` and for
`memory.instructions_sync`, whose statements depend on instruction-file refs of memories the
caller is not served, for `memory.instructions_plan`, whose statements depend on rules the
caller is not served, for `memory.delete_version` when the key moved on after the caller's
read, its recovery reads the key's head or the key holds no head the caller is served, for a
delete of one version of a key of a searchable type (`memory.delete_version`, and the
deletes `memory.apply` and `memory.set_from_messages` make at the version they read), whose
put-back of the chunks that version shares reads rows the caller may not be served, for a
blacklist sweep (`blacklist.sweep`, or `blacklist.add` with `sweep`), which also removes
matches its caller cannot read, for a request whose read scope is narrowed to a user or a
session, by an audience, or does not resolve, whatever it reads, the MCP primer of a token
narrowed to a user or a session included, since the granules it reads hold other users'
rows beside its own ([the request
ledger](../architecture/labels.md#the-request-ledger-of-labelled-rows)), and for
`cost.summary` with `compute` among its `measures`,
as a second guard behind the private work its compute read runs as, should a statement of
that read count on the request: what it leaves out is the figures of the summary's ledger
reads in the caller's scope, and its row makes a later compute read leave the summary out.
They are omitted too for a read by key, id or working-memory block, at a past time too, and
for the read of the document `knowledge.get` serves at an address (in `knowledge.get`,
`knowledge.outline`, `knowledge.synthesize`, `knowledge.bulk_add` or
`knowledge.citations.check`, among others) or of documents or their heads at addresses whose
labels are judged after the read (in `stewardship.assign`, `stewardship.review`,
`knowledge.schema_checks.run`, `knowledge.source.held`, `knowledge.dataset_get`,
`knowledge.query`, `knowledge.source.inspect` or `knowledge.source.locate`, among others),
under a label scope that can leave a row there out, for a list, a count, a search, a
namespace snapshot, or a report or pass that scans a namespace (`memory.inspect`,
`memory.outline`, `namespace.audit`, `namespace.validate`, `memory.sweep_expired`,
`memory.reindex`, and an `insights.query` report over `memory`, `documents`,
`memory_usage_totals` or `memory_record_conflicts`) under a label scope that can leave a
row out, and, in an org that may hold
a labelled row, for every such read and scan, a write's read of a key's head or versions or
of the documents it cites, a change request's settling, a dictionary facet's read of live
versions, a links read's head read and a native withhold's check of an address included, a
knowledge write by address or `governance.declassify`'s selection: a namespace's rows share
storage granules with the rows of the names sorted beside it, a labelled shadow's among them
([reading labelled rows](../architecture/labels.md#reading-labelled-rows)). So are they for
a conversation read, whether or not it finds a turn, under a label scope that reads a label
set and, in an org that may hold a labelled row, under any scope: `conversation.get`,
`conversation.list`, `conversation.threads`, `conversation.compact`, `conversation.update`
under ClickHouse, the saved-message reads, a session search (`conversation.search`, and a
search or a context pack with a conversation leg), the checks of a thread or a turn that
`memory.evidence`, `memory.provenance` and a proposal's sources make, and a write that looks
a turn up by its msg_id (`conversation.append`, `conversation.import`,
`conversation.save_message`, `conversation.unsave_message`) ([conversation
turns](../architecture/labels.md#a-conversation-turn-drawn-from-per-item-reads)). So are
they for the writers of a session that `conversation.delete` and the `deletable` flags read,
a page of session digests, a list of stewardship items and a write's conflict check, under a
label scope that can leave a row out and, in an org that may hold a labelled row, under any
scope. In an org that may hold a labelled row they are omitted for `memory.clear` too, and
for a read keyed by what an earlier read found whatever the caller is served, such as a
removal preview's decisions. A missing run in a named namespace can still show counts.

`Server-Timing` often answers "why was it slow". A large `ch` duration or byte count points
at the query. A large `pg` duration or statement count points at the Postgres statements: a
row lock, a long commit, many round trips ([how `pg` is
counted](../architecture/storage-authority.md#pooled-connections)); the ledger row's
`out_pg_wait_ms` is the time getting a pooled connection, opening one included. An `app`
much larger than `handler` points at the time before the handler: a busy event loop
(`loom.event_loop.lag_ms`), the body read or a gate's read. A large `provider` is the model
calls (embedding, rerank, LLM), which count in `app` but not against the budget. A large
`handler` with a small `provider`, `ch` and `pg` points at the local embedder's inference,
which runs in Loom's process, or at a Postgres connection outside the pool, such as a source
write waiting for its source's lock. A large `handler` with a small `ch` can also be the
request's private work, such as the measure, source-name and grouped `idp_group` reads of
`cost.summary`, or a read that fills a process cache of state past the caller's scope, such
as an org's vector index state, when the request finds it expired. Private work counts in no
`ch` or `pg` part and no `out_ch_*` or `out_pg_*` figure ([query
attribution](../architecture/clickhouse.md#query-attribution)). A call over MCP gets no
header, and a request that reads below the whole namespace (a token pinned to a user, or
an `own_user` or `own_session`
[read scope](../concepts/identities-and-namespaces.md#read-scope-inside-a-namespace)) or is
[marked](../architecture/live-broker.md#marked-requests) gets no `ch` or `pg` part. The
ledger row of a request that reads the whole namespace, over HTTP or MCP, and of a marked
one carries the same figures as `out_provider_wait_ms`, `out_ch_*`, `out_pg_statements`,
`out_pg_elapsed_ms` and `out_pg_wait_ms`. A narrowed op request is a held one (below); a
narrowed `/v1/me/*` request only drops the two parts, and its row keeps the figures.

A request that Loom omits the database details for because of a live mirror, a cleared
namespace, `audit.list`, instruction-file refs, `memory.delete_version`, a version delete,
a blacklist sweep, a narrowed read scope, a compute summary, a label scope, a page of
deleted documents (`knowledge.list` `deleted_only`), or a read, a scan (of a
namespace's range too: `memory.changes`, `namespace.history_coverage`, the history
start a document read at a past time reports), a knowledge write by address or a
conversation read in an org that may hold a labelled row (above), or an
`erasure.request`, `collection.delete`, `person.remove` or `conversation.delete`
whose erasure's counts are withheld from its caller ([counts
withheld](../features/memory/retention-and-erasure.md#counts-withheld)) is a held
request, over HTTP and MCP alike. Its ledger row leaves out the statement figures: it has no
`out_ch_statements`, `out_ch_read_rows`, `out_ch_read_bytes`, `out_ch_elapsed_ms`,
`out_ch_refused`, `out_pg_statements`, `out_pg_elapsed_ms` or `out_pg_wait_ms`. Each
refused statement and each connection checkout adds to the last two, so they grow with
the statements. An admin of the namespace reads that row through `erasure.export`, and
its bytes read would count rows its caller may not be admitted to. `latency_ms`,
`out_provider_wait_ms`, the stage timings (`out_stage_ms`), `out_ch_share_wait_ms` and
`out_ch_share_peak` stay. The row's `args` hold `store_parts_withheld = "true"`, even
when the request ran no statement, and `cost.summary` counts the request's compute only
for an org admin
([compute](../features/observability/cost-and-usage.md#storage-index-memory-and-compute)).
An operator finds a held request's statements in `system.query_log` by its request id
([below](#2-join-the-request-across-systems)). A compute summary's measure reads are
private work, so their statements carry `cost.summary` in `log_comment` and no request id
or call tag: an operator finds them by that comment within the request's time window. An
absent entry reads as not recorded, never as 0.

## 2. Join the request across systems

The same id is in `loom.agent_events.request_id`, the Langfuse trace metadata, and the
span attribute `loom.request_id` in `default.otel_traces`.

```sql
-- the ledger row: operation, identity, latency, success, error_code, tokens, cost, model
SELECT * FROM loom.agent_events WHERE request_id = 'dbg-0001';

-- every ClickHouse statement the request issued
SELECT query_duration_ms, read_rows, read_bytes, substring(query, 1, 200) AS q
FROM system.query_log
WHERE type = 'QueryFinish' AND log_comment LIKE '% dbg-0001%'
ORDER BY event_time_microseconds;

-- its spans
SELECT SpanName, Duration, SpanAttributes['loom.operation'] AS op
FROM default.otel_traces
WHERE SpanAttributes['loom.request_id'] = 'dbg-0001'
ORDER BY Timestamp;
```

A caller can send one `X-Request-Id` on several calls. The word after the id in each
statement's `log_comment` is the call tag the server minted for that call, the `call_tag`
of its ledger row as 32 hex digits, so
`toUUIDOrZero(splitByChar(' ', log_comment)[3]) = '<call_tag>'` keeps one call's
statements. The `log_comment` tags are listed in
[query attribution](../operations/monitoring.md#logs-traces-and-query-attribution). The
`LIKE` above misses the request's private work, which carries no request id
([ClickHouse query attribution](../architecture/clickhouse.md#query-attribution)): what
runs under `ch.op_named` sends `log_comment = '<op>'`, found near the request's time.
Spans go to `default.otel_traces` (in `LOOM_CLICKSTACK_DATABASE` when it is set) when
`LOOM_OTEL_EXPORTER` resolves to `ch`, or to the OTLP endpoint. With Langfuse configured they also go to
[Langfuse](../features/integrations/langfuse.md).

> **Note:** the ledger never stores query text. `loom.agent_events` replaces every
> free-text argument with a `sha256:<16 hex>/<length>` shape, and keeps only the length,
> under `_withheld`, of a document's text, a memory value or a text that reads as high
> ([security](../architecture/security.md#secrets)). To see what was asked, use the search
> trace log below or your own client log.

## 3. Explain a search answer

**Why did this rank here?** `memory.search` with `explain=true` attaches `score_components`
to each served hit: the ranking signals and, after a reranker, its move (`rerank_from`,
`rerank_pos`, `rerank_delta`) and, when the reranker changed the order, its own fused score
(`rank_score_pre_rerank`). A row moved down because its linked code changed carries the
places it moved (`code_changed_places`). A key's newest row served in the place of a
better-ranked row of that key carries `newest_of_key` and, in `newest_of_key_lift`, how
far the place's score is above its own. A replaced fact served directly behind the fact
that replaced it carries `replaced_lift`, how far that place's score is above its own.

```python
out = await agent.call("memory.search", {"query": "refund window", "explain": True})
for h in out["results"]:
    c = h["score_components"]
    print(
        h["memory_key"],
        h["similarity"],
        h["rank_score"],
        c.get("rerank_from"),
        c.get("rank_score_pre_rerank"),
    )
```

`memory.search_trace` takes the arguments of `memory.search` and scores the vector leg
alone (no fusion, assembly or reranker), returning, per hit, `similarity`, `distance`,
`entity_boost`, `rank_score`, `rank` and `source`.

**Why did it abstain?** Read the `memory.search` answer itself:

| Field                                     | Tells you                                                                                                                                  |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `abstain`, `abstain_code`                 | Which gate fired: `no_match`, `below_threshold`, `entity_absent`, `low_calibrated_confidence`, `page_expired`.                             |
| `retrieval_risk`, `retrieval_confidence`  | How far the best hit is from the gates.                                                                                                    |
| `calibration_explanation`                 | Which similarity gates were in force (calibrated from the embedder, or the scalar fallbacks).                                              |
| `degraded`                                | What this read fell back on or left out (a provider, a store read or a gate), each `source: effect (kind)`; absent when nothing was noted. |
| `pending_extraction`                      | Deferred `set_from_messages` batches not yet extracted; above 0, an empty answer is not proof of absence.                                  |
| `namespaces_searched`, `candidates_total` | Whether the search's scope and its candidates held the namespaces and rows you expected.                                                   |

`calibration.get` shows the thresholds calibration gives a namespace and which tier
(namespace, cluster, scalar) produced them; a search's `min_similarity`, or the
namespace's default for it, outranks the noise floor shown.
[Retrieval and ranking](../concepts/retrieval-and-ranking.md) explains each term.

**What did an agent search, over time?** Needs `LOOM_SEARCH_TRACE_LOG_ENABLED=true`
(default off). `memory.search_trace_log(since_hours=, agent=, run_id=)` returns one row
per search: `returned_keys`, `returned_scores`, `abstain`, `retrieval_risk`,
`latency_ms`, and the `query` when `LOOM_LANGFUSE_CAPTURE_IO_LEVEL` is not `off` (its
default is `off`, so by default the rows carry keys and scores without the question). A
query Loom composed from stored records is logged only when none of them may be a
rolling source's copy, so the search `memory.ask` runs to follow an entity always logs an
empty `query` ([rolling sources](../architecture/source-governance.md#rolling-sources)).
An empty answer names its reason in `empty_reason`: `log_off` when the deployment does
not record searches, `own_rows_only` when the caller is not an admin of the namespace
and so sees only its own searches.

## Diagnose coding-agent overhead

Separate three clocks: the agent's model requests, its tool and local work, and the
Loom request. A Loom trace measures the last one. The caller must supply its own
model duration, input/output and cache usage, and tool-call groups. Several tools
issued in one model response are several tool calls but one model turn; replacing
them with a batch does not necessarily save a model round trip. Concurrent spans
can overlap, so summing their duration is not elapsed agent time.

For a completed code call, inspect the handler result's content counts and work:

```sql
SELECT request_id, trace_id, operation, latency_ms, response_tokens,
       args['out_grep_match_lines'] AS grep_lines,
       args['out_grep_related_lines'] AS grep_related_lines,
       args['out_source_bodies'] AS bodies,
       args['out_source_windows'] AS source_windows,
       args['out_source_chars'] AS source_chars,
       args['out_elided_bodies'] AS elided_bodies,
       args['out_lesson_rows'] AS lessons,
       args['out_lesson_chars'] AS lesson_chars,
       args['out_lesson_rows_omitted'] AS omitted_lessons,
       args['out_ch_elapsed_ms'] AS ch_ms,
       args['out_ch_refused'] AS ch_refused,
       args['out_ch_share_wait_ms'] AS share_wait_ms,
       args['out_ch_share_peak'] AS share_peak,
       args['out_stage_ms'] AS stages
FROM loom.agent_events
WHERE org = 'acme' AND namespace = 'repository'
  AND operation LIKE 'code.%' AND kind = 'request'
ORDER BY ts DESC
LIMIT 20;
```

An absent map entry is unknown, including rows written by an older build. A zero
count says what that result contained; it does not explain why a lesson was absent.
The [telemetry field definitions](../features/observability/telemetry.md#the-ledger)
name the measured containers and character units.

For an MCP result that carries `trace_run_id`, including `code.read`, use that
value with the same organization and namespace in `loom.code_search_trace.trace_run_id`
and `loom.agent_events.args['out_trace_run_id']`.

For grep in matches mode, compare line and body counts to see what the response
returned. Check coverage and partial-result flags before interpreting zero lines.
The ledger stage timings include inline lesson work with the exporter disabled.
A trace row written before enrichment can contain fewer stages than the request
row.

Use `trace_id` to find the same request in the configured trace backend. The
[Langfuse integration](../features/integrations/langfuse.md) forwards the existing
span tree and these numeric response attributes when its credentials and OTel are
configured. An installed integration alone does not establish export: check
`GET /v1/health?include=langfuse` for local processor state, then verify a known
request in the remote project. Local exporter state is not proof of remote delivery.

Retain the caller's trajectory and the scoped ledger before removing a disposable
evaluation environment. Include failed calls, distinguish interrupted attempts from
failed solutions, and keep setup and judging costs separate from coding costs.
Record whether source and lessons were present before attributing a bad patch to
retrieval. Successful delivery does not establish relevance or correct use.

## 4. Explain a write

- **The write's own answer.** `memory.set` returns `status`, `conflict_verdict`, `peers`,
  `duplicate_of`, `merged_into_key`, `noop` and `advisories`. A write that "disappeared"
  was usually merged into a canonical match or marked a duplicate. `advisories` names a
  double-encoded or oversized value.
- **Its history.** `memory.history` lists a key's versions from `loom.memory_versions`.
  `memory.provenance` says who wrote it, from which source, session and run.
- **What extraction dropped.** `memory.extraction_status` lists deferred
  `set_from_messages` batches (`pending`, `failed`). `loom drops --namespace <ns>` prints
  what the pipeline discarded, truncated or gave up on, by stage and reason
  ([memory ingest drops](../operations/maintenance.md#memory-ingest-drops)). A
  `set_from_messages` response carries `pipeline_errors` and per-step `stage_ms`
  ([extraction pipeline](extraction-pipeline.md)).
- **The audit trail.** `audit.list(event_type=, since=)` reads `loom.audit_log`: who
  changed what, with a per-row content hash. Every write that creates or changes memory
  leaves a hash-only row ([audit](../features/observability/audit.md)).
- **A run's view.** `run.get(run_id)` returns what a run was served (`recalled_keys`), what
  it wrote, its turns and its cost ([trace and resume](trace-and-resume.md)).
- **Where its time went.** `loom.write_trace` holds a row per write and per step the write
  ran after its answer ([below](#where-a-writes-time-went)).

### Where a write's time went

A request has a row in `loom.write_trace` once its durable write of a memory or its shared
copy, a record, a working memory entry or a conversation message returns. Each step it ran
after its answer has a row of its own, with `step` set, under the request's `request_id`,
operation, org and namespace.

| Column          | A request's row                                                                                                                 | A step's row                  |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------- | ----------------------------- |
| `latency_ms`    | Its answer's latency.                                                                                                           | The step's run.               |
| `accepted_ms`   | From its start to the return of its first durable write.                                                                        | 0                             |
| `lag_ms`        | 0                                                                                                                               | From its queueing to its end. |
| `span_ms`       | The wall of each traced span it ran and of its fences' admission and release (`fence.admit`, `fence.release`), summed per name. | The step's own spans.         |
| `ch_statements` | Its own ClickHouse statements; `loom.agent_events` also counts those its steps sent before its row.                             | The step's own.               |
| `provider_ms`   | Its wait on model providers.                                                                                                    | The step's own.               |
| `failed`        | It failed after its durable write.                                                                                              | It raised.                    |

- `accepted_ms` ends when its first durable write returns, so a `memory.set` that then
  supersedes the peers it refines is accepted when its own row landed.
- `ch_statements` leaves out the request's private work, as `loom.agent_events` and
  `Server-Timing` do, such as its reads of a derived shadow's document heads by address
  ([ClickHouse query attribution](../architecture/clickhouse.md#query-attribution)).
- Spans nest and run concurrently, so the walls in `span_ms` overlap. The trace waterfall
  does not show the fence spans.
- A span a write did not run has no key in `span_ms`, and a missing key reads as 0: filter
  with `mapContains`, as below, to count only the rows that hold it.
- A step that catches its own errors, as the graph projection does, logs them and does not
  set `failed`.
- The rows hold no content or caller; `request_id` joins `loom.agent_events`.
- A [marked request](../architecture/live-broker.md#marked-requests) has no row, and neither
  does a write refused before its durable write, such as one whose fence admission failed:
  `loom.agent_events` holds the refused ones.
- `LOOM_WRITE_TRACE_ENABLED=false` writes no rows; it is on by default.

```sql
SELECT operation, count() AS writes,
       quantile(0.5)(latency_ms) AS p50_ms, quantile(0.5)(accepted_ms) AS accepted_p50_ms,
       quantileIf(0.5)(span_ms['memory.write.insert'],
                       mapContains(span_ms, 'memory.write.insert')) AS insert_p50_ms
FROM loom.write_trace
WHERE org = 'acme' AND step = '' AND ts > now() - INTERVAL 1 HOUR
GROUP BY operation ORDER BY writes DESC
```

## Related

- [Troubleshooting](../operations/troubleshooting.md)
- [Monitoring](../operations/monitoring.md)
- [Telemetry](../features/observability/telemetry.md)
- [System overview](../architecture/system-overview.md)
- [Performance tuning](performance-tuning.md)
