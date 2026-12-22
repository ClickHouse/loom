-- The spend rollup gains each bot's spend over its org (scope 'b', namespace '', user_id
-- the bot), which a bot's daily cost quota reads (server/observability/budget.py). The
-- budget readers select 'n' and 'u' only, so their figures do not change.
--
-- The query is 170_agent_spend_hourly.sql's with a third grouping set, (org, bot, hour).
-- Under GROUPING SETS a column outside the set takes its type's default, so `namespace`
-- and `operation` are '' in the bot set. Its output columns are the old ones, so this is
-- no view cutover (the runner would take it as already run), and none is needed: a
-- refresh running across the change folds with the old query and writes its mark, the
-- next one folds after that mark with the new query, and no row is counted twice. The
-- folds before the new query wrote no bot rows, so a bot's daily cost reads low until
-- their hours leave the 24-hour window.
ALTER TABLE loom.agent_spend_hourly_refresh MODIFY QUERY
WITH
    greatest(
        (SELECT max(ingested_hwm) FROM loom.agent_spend_hourly
         WHERE org = '' AND namespace = '' AND scope = 'w'),
        now64(3) - toIntervalHour(25)) AS folded,
    (SELECT min(ingested_at)
     FROM (SELECT ingested_at FROM loom.agent_events
           WHERE upstream_cost_usd > 0 AND ts >= now64(3) - toIntervalDay(2)
             AND ingested_at > folded
           UNION ALL
           SELECT ingested_at FROM loom.agent_events_private
           WHERE upstream_cost_usd > 0 AND ts >= now64(3) - toIntervalDay(2)
             AND ingested_at > folded)) AS first_unfolded,
    least(if(first_unfolded > folded, first_unfolded + toIntervalHour(1), now64(3)),
          now64(3) - toIntervalSecond(70)) AS fold_to
SELECT
    org,
    namespace,
    multiIf(grouping(bot) = 0, 'b', grouping(uid) = 0, 'u', 'n') AS scope,
    if(grouping(bot) = 0, bot, uid) AS user_id,
    operation,
    hour,
    sum(upstream_cost_usd) AS cost_usd,
    fold_to AS ingested_hwm
FROM (
    SELECT org, namespace, if(user_id IN ('', '-'), '', user_id) AS uid, bot, operation,
           toDateTime(toStartOfHour(ts)) AS hour, upstream_cost_usd
    FROM loom.agent_events
    WHERE upstream_cost_usd > 0 AND ts >= now64(3) - toIntervalDay(2)
      AND ingested_at > folded AND ingested_at <= fold_to
    UNION ALL
    SELECT org, namespace, if(user_id IN ('', '-'), '', user_id) AS uid, bot, operation,
           toDateTime(toStartOfHour(ts)) AS hour, upstream_cost_usd
    FROM loom.agent_events_private
    WHERE upstream_cost_usd > 0 AND ts >= now64(3) - toIntervalDay(2)
      AND ingested_at > folded AND ingested_at <= fold_to
)
GROUP BY GROUPING SETS ((org, namespace, operation, hour), (org, namespace, uid, hour),
                        (org, bot, hour))
HAVING NOT (grouping(uid) = 0 AND uid = '') AND NOT (grouping(bot) = 0 AND bot = '')
UNION ALL
SELECT
    '' AS org,
    '' AS namespace,
    'w' AS scope,
    '' AS user_id,
    '' AS operation,
    toDateTime(0) AS hour,
    toDecimal128(0, 6) AS cost_usd,
    fold_to AS ingested_hwm
HAVING fold_to > folded
-- One insert stream, squashed into one block whatever its size, so the refresh writes
-- one part: the sentinel and the rows it vouches for commit together.
SETTINGS max_insert_threads = 1, min_insert_block_size_rows = 1000000000000,
    min_insert_block_size_bytes = 0;
