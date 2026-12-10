# Alerts

The Helm chart ships alert rules for the Prometheus Operator (a `PrometheusRule`) when
`alerts.prometheusRule.enabled` is set, for a deployment that exports Loom's metrics over
OTLP into Prometheus. Each section below is one rule's runbook: what it means, the first
step, and where to look next. The [telemetry](../features/observability/telemetry.md) page
lists the metrics they read.

The usage meter's rules (the `meter` group) cover server and worker processes. A `loom`
command exports no metrics: its lost meter increments are in its own ERROR line
([billing](billing.md#what-can-be-lost)).

## LoomMeterUnlanded

`loom.meter.unlanded_s` of one process has stayed above 600 s for 5 minutes: none of its
usage-meter flushes to `loom.usage_meter` has landed for ten intervals at the default 60 s
interval. Billing reads that process's totals late; it keeps them in memory, and loses them
if it stops before a flush lands.

First step: the process's log for `usage_meter: flush of … keys failed`, which names the
ClickHouse error. Then the insert path to ClickHouse from that process: its pool
(`loom.ch.pool.*`), the service's health, and `system.query_log` for inserts tagged
`usage_meter.flush`.

## LoomMeterLost

`loom.meter.lost_total` rose: usage-meter increments that never reached the table, so an
invoice built from it is short. `reason` says how:

- `final_flush`: the process's last flush, at shutdown or exit, failed or ran out of
  time. Its log has one `usage_meter: final flush failed` line per org with the process
  and the running total of each (day, meter) holding increments it had not landed. A flush
  that seemed to fail may have landed anyway: ClickHouse keeps an insert it received after
  the process stopped waiting.
- `dropped_day`: the process's clock went back across midnight, to a day whose totals it had
  already landed and dropped; the increment was refused rather than restarting that day's
  total from zero.

First step: for `final_flush`, the process's log just before the ERROR line. A
`usage_meter: final flush timed out after 5 s` WARNING means ClickHouse did not answer in
time; `usage_meter: flush of … keys failed` or `usage_meter: final flush could not run`
names the error; no line before it means the shutdown's own budget cancelled the flush.
Then the same ClickHouse checks as LoomMeterUnlanded, at the time the process stopped. For
`dropped_day`, the host's clock sync. Billing adjusts by the ERROR line
([billing](billing.md#what-can-be-lost)).

## LoomMeterNoOrgSpend

`loom.meter.unattributed_cost_nano_usd{reason="no_org"}` rose: a model call was made for no
org and was not the deployment's own, so its spend is billed to nobody.

First step: the ledger's cost rows with no org (`loom.agent_events` with `org` `-` or empty
and `upstream_cost_usd` above 0) name the operation or worker that made the call. A
background job must name the org of the rows it works on (`server.llm.customer.for_org`),
and a call for the deployment itself must run as `customer.system()`.

## LoomMeterUnadmittedRequests

`loom.meter.unmetered_requests{reason="no_admission"}` rose: a route answered requests `ok`
without going through the op gate's admission, so the usage meter bills none of them.

First step: the `ok` request rows of the alert's window in `loom.agent_events`, grouped by
`operation` and `transport`: the route that wrote them is one that authorizes outside
`gates.authorize` and must record its admission (`request_work`'s `admitted`) as the op gate
does.

## Related

- [Billing](billing.md)
- [Monitoring](monitoring.md)
- [Telemetry](../features/observability/telemetry.md)
