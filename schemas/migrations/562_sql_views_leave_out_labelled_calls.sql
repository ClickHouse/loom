-- The two ledger views leave out each row that carries labels (`args['row_labels']`,
-- `server.core.event_source.ROW_LABELS`): the row of a call filed under the namespace of
-- the row it acts on, which it reached through a per-item decision or a labelled row, is
-- listed by the server only to a caller that row is served to, a judgement of each
-- caller's label scope and item lists that a view cannot make. Each view is replaced with
-- the same columns and sources and that term added to both reads of its union, where the
-- marked table's `args` is read before it is masked.

CREATE OR REPLACE VIEW loom.sql_v1_agent_events
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    ts, org, namespace, agent, user_id, session_id, run_id, operation, kind, request_id,
    trace_id, latency_ms, success, error_code, status_class, memory_key, input_tokens,
    output_tokens, embedding_tokens, llm_calls, upstream_cost_usd, bytes_written, model,
    consumer, subject, transport
FROM (SELECT raw.ts AS ts, raw.org AS org, raw.namespace AS namespace, raw.agent AS agent, raw.user_id AS user_id, raw.session_id AS session_id, raw.run_id AS run_id, raw.operation AS operation, raw.request_id AS request_id, raw.trace_id AS trace_id, raw.memory_key AS memory_key, raw.impersonated_by AS impersonated_by, raw.kind AS kind, raw.build_commit AS build_commit, raw.instance AS instance, raw.instance_label AS instance_label, raw.consumer AS consumer, raw.traffic_class AS traffic_class, raw.subject AS subject, raw.transport AS transport, raw.slo_class AS slo_class, raw.budget_ms AS budget_ms, raw.ingested_at AS ingested_at, raw.mirror_marked AS mirror_marked, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.latency_ms), 'UInt32') AS latency_ms, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.input_tokens), 'UInt32') AS input_tokens, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.output_tokens), 'UInt32') AS output_tokens, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.embedding_tokens), 'UInt32') AS embedding_tokens, CAST(if(raw.mirror_marked != 0, CAST(0, 'Decimal(18, 6)'), raw.upstream_cost_usd), 'Decimal(18, 6)') AS upstream_cost_usd, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt64'), raw.bytes_written), 'UInt64') AS bytes_written, CAST(if(raw.mirror_marked != 0, CAST(false, 'Bool'), raw.success), 'Bool') AS success, CAST(if(raw.mirror_marked != 0, CAST('', 'LowCardinality(String)'), raw.error_code), 'LowCardinality(String)') AS error_code, CAST(if(raw.mirror_marked != 0, CAST(map(), 'Map(LowCardinality(String), String)'), raw.args), 'Map(LowCardinality(String), String)') AS args, CAST(if(raw.mirror_marked != 0, CAST('', 'LowCardinality(String)'), raw.model), 'LowCardinality(String)') AS model, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt16'), raw.llm_calls), 'UInt16') AS llm_calls, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.response_tokens), 'UInt32') AS response_tokens, CAST(if(raw.mirror_marked != 0, CAST('', 'LowCardinality(String)'), raw.status_class), 'LowCardinality(String)') AS status_class FROM (SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
  AND NOT has(args.keys, 'row_labels') UNION ALL SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events_private WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
  AND NOT has(args.keys, 'row_labels')) AS raw
      WHERE NOT match(raw.namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$'))
WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY;

CREATE OR REPLACE VIEW loom.sql_v1_usage_daily
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    toDate(ts, 'UTC') AS day, org, namespace, agent, operation, kind,
    count() AS ops,
    countIf(mirror_marked = 0 AND NOT success) AS errors,
    sum(input_tokens) AS input_tokens,
    sum(output_tokens) AS output_tokens,
    sum(embedding_tokens) AS embedding_tokens,
    sumIf(llm_calls, mirror_marked = 0) AS llm_calls,
    sum(upstream_cost_usd) AS upstream_cost_usd,
    sumIf(bytes_written, mirror_marked = 0) AS bytes_written,
    sumIf(latency_ms, mirror_marked = 0) AS latency_sum_ms,
    ifNotFinite((quantilesIf(0.5, 0.95)(latency_ms, mirror_marked = 0) AS q)[1], 0) AS latency_p50_ms,
    ifNotFinite(q[2], 0) AS latency_p95_ms
FROM (
    SELECT raw.ts AS ts, raw.org AS org, raw.namespace AS namespace,
        if(raw.mirror_marked = 0, raw.agent, '-') AS agent,
        if(raw.mirror_marked = 0, raw.operation, '-') AS operation,
        if(raw.mirror_marked = 0, raw.kind, '-') AS kind,
        raw.mirror_marked AS mirror_marked, raw.success AS success,
        raw.input_tokens AS input_tokens, raw.output_tokens AS output_tokens,
        raw.embedding_tokens AS embedding_tokens, raw.llm_calls AS llm_calls,
        raw.upstream_cost_usd AS upstream_cost_usd, raw.bytes_written AS bytes_written,
        raw.latency_ms AS latency_ms
    FROM (SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
  AND NOT has(args.keys, 'row_labels') UNION ALL SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events_private WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
  AND NOT has(args.keys, 'row_labels')) AS raw
    WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
)
GROUP BY day, org, namespace, agent, operation, kind;
