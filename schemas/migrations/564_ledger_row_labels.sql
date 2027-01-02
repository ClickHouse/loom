-- The ledger's rows carry the labels of the row a call was filed through, and the readers
-- of who called, which op and when serve such a row only to a caller those labels serve.
--
-- `row_labels`: the JSON of the fields the call's access rows carry to be judged by, on the
-- row of a call filed under the namespace of the row it acts on, which it reached through
-- a per-item decision or a row held in the namespace's derived shadow
-- (`server.core.event_source.ROW_LABELS`); '' on every other row, and on every row a build
-- that writes none stores. A column of its own, outside the projections of both streams,
-- so a build that does not read it never hands it out.
ALTER TABLE loom.agent_events
    ADD COLUMN IF NOT EXISTS `row_labels` String DEFAULT '' AFTER `cost_by_model`;
ALTER TABLE loom.agent_events_private
    ADD COLUMN IF NOT EXISTS `row_labels` String DEFAULT '' AFTER `cost_by_model`;

-- The two SQL surface ledger views leave out each row that carries labels: the server lists
-- such a row only to a caller its labels serve, a judgement of each caller's label scope
-- and item lists that a view cannot make. Each view is replaced with the same columns and
-- sources and that term added to both reads of its union.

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
  AND row_labels = '' UNION ALL SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events_private WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
  AND row_labels = '') AS raw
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
  AND row_labels = '' UNION ALL SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events_private WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
  AND row_labels = '') AS raw
    WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
)
GROUP BY day, org, namespace, agent, operation, kind;

-- The cost roll-up folds no row that carries labels into its states, so no summary that
-- reads it counts such a row for a caller its labels do not serve: `cost.summary` counts
-- the rows a caller is served from the events, beside the roll-up, whichever window it
-- reads. `labelled_ops_state` counts the rows each group left out; no read serves it, and
-- it changes the view's output columns, which a cutover needs.
-- No stored row carries labels before this file, so the roll-up's states need no
-- rewrite: the runner applies the MODIFY QUERY through server/core/schema/view_cutover.py
-- (stopping the view and waiting until no replica runs a refresh), and the new query folds
-- from the marks the old one left.
-- loom: view-cutover loom.agent_cost_rollup_refresh
ALTER TABLE loom.agent_cost_rollup_daily
    ADD COLUMN IF NOT EXISTS `labelled_ops_state` AggregateFunction(count)
        AFTER `marked_ops_state`;

ALTER TABLE loom.agent_cost_rollup_refresh MODIFY QUERY
WITH
    toStartOfMonth(now('UTC')) AS this_month,
    this_month - toIntervalMonth(1) AS last_month,
    ifNull((SELECT max(ingested_hwm) FROM loom.agent_cost_rollup_daily
            WHERE org = '' AND namespace = '' AND agent = '' AND day = last_month
              AND operation = ''), toDateTime64(0, 3)) AS last_mark,
    ifNull((SELECT max(ingested_hwm) FROM loom.agent_cost_rollup_daily
            WHERE org = '' AND namespace = '' AND agent = '' AND day = this_month
              AND operation = ''), toDateTime64(0, 3)) AS this_mark,
    ifNull((SELECT max(ts_hwm) FROM loom.agent_cost_rollup_daily
            WHERE org = '' AND namespace = '' AND agent = '' AND day >= last_month
              AND operation = ''), toDateTime64(0, 3)) AS since,
    toDateTime64(last_month, 3, 'UTC') AS last_start,
    toDateTime64(this_month, 3, 'UTC') AS this_start,
    toDateTime64(this_month + toIntervalMonth(1), 3, 'UTC') AS next_start,
    ifNull((SELECT min(ingested_at)
            FROM (SELECT ts, org, ingested_at FROM loom.agent_events
                  UNION ALL SELECT ts, org, ingested_at FROM loom.agent_events_private)
            WHERE org != '' AND ts > since
              AND ((ts >= last_start AND ts < this_start AND ingested_at > last_mark)
                OR (ts >= this_start AND ts < next_start AND ingested_at > this_mark))),
           toDateTime64(0, 3)) AS first_unfolded,
    least(if(first_unfolded > toDateTime64(0, 3), first_unfolded + toIntervalHour(1), now64(3)),
          now64(3) - toIntervalSecond(70)) AS fold_to
SELECT
    org,
    namespace,
    agent,
    toDate(ts, 'UTC') AS day,
    operation,
    sumStateIf(upstream_cost_usd, mirror_marked = 0 AND row_labels = '') AS cost_usd_state,
    sumStateIf(toUInt64(input_tokens) + toUInt64(output_tokens), mirror_marked = 0 AND row_labels = '')
        AS tokens_state,
    sumStateIf(toUInt64(embedding_tokens), mirror_marked = 0 AND row_labels = '') AS embed_tokens_state,
    countStateIf(mirror_marked = 0 AND row_labels = '') AS ops_state,
    sumStateIf(toUInt64(1), mirror_marked = 0 AND success = false AND row_labels = '') AS errors_state,
    sumStateIf(toUInt64(latency_ms), mirror_marked = 0 AND row_labels = '') AS latency_sum_state,
    quantilesStateIf(0.5, 0.95, 0.99)(latency_ms, mirror_marked = 0 AND row_labels = '')
        AS latency_quantile_state,
    sumStateIf(upstream_cost_usd, mirror_marked != 0 AND row_labels = '') AS marked_cost_usd_state,
    sumStateIf(toUInt64(input_tokens) + toUInt64(output_tokens), mirror_marked != 0 AND row_labels = '')
        AS marked_tokens_state,
    sumStateIf(toUInt64(embedding_tokens), mirror_marked != 0 AND row_labels = '')
        AS marked_embed_tokens_state,
    countStateIf(mirror_marked != 0 AND row_labels = '') AS marked_ops_state,
    countStateIf(row_labels != '') AS labelled_ops_state,
    least(max(ts), now64(3)) AS ts_hwm,
    toDateTime64(0, 3) AS ingested_hwm
FROM (SELECT ts, org, namespace, agent, operation, latency_ms, input_tokens, output_tokens,
             embedding_tokens, upstream_cost_usd, success, mirror_marked, ingested_at,
             row_labels
      FROM loom.agent_events
      UNION ALL
      SELECT ts, org, namespace, agent, operation, latency_ms, input_tokens, output_tokens,
             embedding_tokens, upstream_cost_usd, success, mirror_marked, ingested_at,
             row_labels
      FROM loom.agent_events_private)
WHERE org != '' AND ts > since AND ingested_at <= fold_to
  AND ((ts >= last_start AND ts < this_start AND ingested_at > last_mark)
    OR (ts >= this_start AND ts < next_start AND ingested_at > this_mark))
GROUP BY org, namespace, agent, day, operation
UNION ALL
SELECT
    '' AS org,
    '' AS namespace,
    '' AS agent,
    month AS day,
    '' AS operation,
    sumStateIf(toDecimal64(0, 6), false) AS cost_usd_state,
    sumStateIf(toUInt64(0), false) AS tokens_state,
    sumStateIf(toUInt64(0), false) AS embed_tokens_state,
    countStateIf(false) AS ops_state,
    sumStateIf(toUInt64(0), false) AS errors_state,
    sumStateIf(toUInt64(0), false) AS latency_sum_state,
    quantilesStateIf(0.5, 0.95, 0.99)(toUInt32(0), false) AS latency_quantile_state,
    sumStateIf(toDecimal64(0, 6), false) AS marked_cost_usd_state,
    sumStateIf(toUInt64(0), false) AS marked_tokens_state,
    sumStateIf(toUInt64(0), false) AS marked_embed_tokens_state,
    countStateIf(false) AS marked_ops_state,
    countStateIf(false) AS labelled_ops_state,
    since AS ts_hwm,
    fold_to AS ingested_hwm
FROM (SELECT arrayJoin([last_month, this_month]) AS month)
WHERE fold_to > if(month = this_month, this_mark, last_mark)
GROUP BY month
-- The refresh's INSERT runs with these settings: one insert stream, squashed
-- into one block of up to 2^32 rows (the server caps the setting there), so
-- each month gets one part: its sentinel and the rows it vouches for commit
-- together.
SETTINGS max_insert_threads = 1, min_insert_block_size_rows = 1000000000000,
    min_insert_block_size_bytes = 0;
