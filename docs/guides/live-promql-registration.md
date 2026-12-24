# Register a Prometheus-compatible API for live reads

A PromQL live source is a Prometheus-compatible query API that agents read at request
time. A namespace admin registers it with a host and, unless the API takes none, a
credential, and approves named query templates. Before any request Loom checks each
query's range, step and points against the source's caps, and adds the source's enforced
label matchers to every selector. Registration, checks and approval work as for
[another ClickHouse](live-clickhouse-registration.md); this page covers what differs. The
operations are experimental.

## Where the boundary is

The credential, or a tenant header the API enforces, decides what Loom can read. Give
Loom a token scoped to the series its readers may see, or put a label-enforcing proxy in
front of the API and register the proxy. The enforced matchers are a second guard: Loom
adds them to every selector and withholds a returned series that contradicts one, so a
query that forgets a tenant label reads only that tenant's series even when the API
ignores the label. They do not replace a scoped credential: a function such as
`label_replace` can rewrite labels after the selector ran.

Queries and their parameters appear in the API's own query log, as any client's do.

## Register the source

Loom connects over HTTPS on port 443 by default; plain HTTP is accepted only to a
loopback address, at the checks and at every later request: while the host of a source
registered with `secure: false` resolves to another address, its calls read
`unavailable: registration_refused` and a check fails item 2. The host is vetted as for
any live source (`LOOM_LIVE_PRIVATE_HOSTS`, `outbound_hosts_mode`), and each request goes
to the vetted address with the registered host as its `Host` header and TLS server name.
Loom never follows a redirect, which could carry the credential to another host.

```bash
loom live source add --namespace team --name metrics --engine promql \
  host=metrics.example.com \
  'promql:={"auth": "bearer", "tenant_header": "X-Scope-OrgID", "tenant_value": "acme",
            "enforced_matchers": [{"label": "tenant", "op": "=", "value": "a"}]}' \
  'limits:={"max_series": 500}' --credential-env METRICS_TOKEN
```

The `promql` options:

| Option              | Default  | What it does                                                                                                                                                                                                                                                                                                                                           |
| ------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `path_prefix`       | none     | The path before `/api/v1`, such as `/prometheus`.                                                                                                                                                                                                                                                                                                      |
| `auth`              | `bearer` | `bearer`: the credential is a token. `basic`: `login` and the credential as its password. `none`: no credential, and the source's `credential_mode` is `none`.                                                                                                                                                                                         |
| `tenant_header`     | none     | A header every request sends, such as `X-Scope-OrgID`. Headers Loom sets itself (`Host`, `Authorization`, `Accept`, `Cookie`, `traceparent` and the like) are refused.                                                                                                                                                                                 |
| `tenant_value`      | none     | The tenant header's value, printable ASCII with no space at either end; required with `tenant_header`.                                                                                                                                                                                                                                                 |
| `enforced_matchers` | none     | Up to 16 matchers, each `label`, `op` (`=`, `!=`, `=~` or `!~`) and `value`. A regular expression is RE2, matched whole, with `.` matching a newline, as Prometheus 3 compiles it. One that compiles past RE2's memory bound of 1 MiB, such as a long repeat of a Unicode class, is refused: shorten the pattern or the repeat. `__name__` is refused. |

The mode follows `auth`: a `credential_mode` that differs from it is refused. A PromQL
source reads no tables, so `objects`, `attested_objects`, `required_filters`,
`value_columns`, `cluster_reads`, `database` and `replica_hosts` are refused. A re-add
that leaves `promql` out keeps the stored options; one that sends it replaces them whole.
The path prefix, `auth` and the tenant decide where the credential goes, as the host and
login do: a re-add that changes one sends the credential again, and the approved
operations wait for approval again.

On the dashboard, Library → Sources → Live adds a PromQL source with the same fields:
Auth in place of a mode control, the matchers as a list, and the four caps.

## Caps

| Limit                   | Default | What it bounds                                                                  |
| ----------------------- | ------- | ------------------------------------------------------------------------------- |
| `max_range_s`           | 7 days  | The range of a call, and every `[range]` written in its query.                  |
| `min_step_s`            | 15 s    | A call's step, and every subquery's resolution.                                 |
| `max_points_per_series` | 11,000  | `floor((end - start) / step) + 1`, the points one series of a range call holds. |
| `max_series`            | 500     | The series one call returns; more read `cut_off: series` with `truncated`.      |

The checks run in this order, before any request and before the call draws on the
source's budget: a step below `min_step_s` reads `refused: param_invalid`; a range wider
than `max_range_s` reads `refused: required_filter_missing`; more points than the cap read
`refused: estimate_over_budget` with the points in `estimate.points` and a sentence
naming the smallest step and the widest range that fit; a `[range]` in the query wider
than `max_range_s` reads `refused: required_filter_missing`. Under a `max_range_s` of 31
days, thirty days at a 15 s step is 172,801 points per series, which an 11,000-point cap
refuses with "Use a step of at least 236 s, or a range of at most 45 h." Under the default
7 days the range is refused first.

## Checklist

| Item                     | What must hold                                                                                                                                                       |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1 `host`                 | The host resolves to an address Loom may reach.                                                                                                                      |
| 2 `tls`                  | `secure` is true unless the address is loopback.                                                                                                                     |
| 3 `promql_login`         | `/api/v1/status/buildinfo` answers under the credential and the tenant header; it names the version.                                                                 |
| 4 `promql_query_api`     | `vector(1)` answers one sample.                                                                                                                                      |
| 5 `promql_tenant_header` | The tenant header, when set, has a value.                                                                                                                            |
| 6 `promql_matchers`      | Every enforced matcher is valid; the item names them, or says there are none.                                                                                        |
| 7 `promql_caps`          | `min_step_s` is at least 1 s, `max_range_s` at least `min_step_s`, `max_points_per_series` from 2 to 1,000,000 and `max_series` at least 1; the item names the four. |
| 8 `golden`               | Each operation's golden parameters answer its declared result type.                                                                                                  |

The Live tab shows what each item names under its sentence, and `loom live source check`
prints it under a failing item. The scheduled checks run items 1 to 7 again; `golden`
keeps what approval found.

## Named operations

A PromQL operation holds a `promql` template and a `query` kind, `range` or `instant`,
in place of `sql`:

```json
{
  "description": "Request metrics of the example services.",
  "operations": [
    {
      "id": "request_rate",
      "title": "Request rate",
      "description": "Requests per second of one service, by instance.",
      "promql": "sum by (instance) (rate(http_requests_total{service=\"${service}\"}[5m]))",
      "query": "range",
      "params": [
        { "name": "service", "type": "string", "required": true, "max_length": 64 },
        {
          "name": "start",
          "type": "datetime",
          "required": true,
          "pair": "end",
          "max_range_s": 86400
        },
        { "name": "end", "type": "datetime", "required": true, "pair": "start" },
        { "name": "step", "type": "duration", "required": true, "min": 15 }
      ],
      "columns": [
        { "name": "metric", "type": "Map(String, String)" },
        { "name": "values", "type": "Array(Tuple(Float64, String))" }
      ],
      "golden_params": { "service": "api", "start": "now-1h", "end": "now", "step": "60s" }
    }
  ]
}
```

- A `range` operation declares `start` and `end`, a required datetime pair, and `step`, a
  required duration whose `min` is at least the source's `min_step_s`. An `instant`
  operation may declare `time`, an unpaired datetime, and nothing else of these.
- Each `${name}` names one other declared parameter, and each other parameter is used.
  Inside a double-quoted string it takes a `string` or `enum` value, escaped as a PromQL
  string; in the value of a `=~` or `!~` matcher a `string` value is also regex-quoted, so
  it matches only itself. Outside quotes it takes a required `int`, `float` or `duration`
  value, a duration written in seconds. Any other placement is refused when the spec is
  set.
- `columns` is the result type's shape: a `range` operation answers a matrix (`metric`,
  `values`), an `instant` one a vector (`metric`, `ts`, `value`) or a scalar (`ts`,
  `value`). Each row is one series, sorted by its labels.
- The `golden` check sends one request of each operation's kind with its golden
  parameters, under the checklist's bound, and compares the result type with `columns`.
  It draws on no budget.

Call it with its parameters:

```bash
loom live query team/metrics/request_rate service=api start=now-1h end=now step=60s
```

The command prints `estimate: 61 points per series; refused above 11000 points per series`
before the rows; `--estimate-only` prints that line alone and sends nothing to the API.

## Ad hoc queries

Where ad hoc text is on (the deployment's `live_sql_enabled` and the source's
`ad_hoc_sql`, as for [ad hoc SQL](../features/live-queries.md#ad-hoc-sql)), a call may send
a query in place of an operation: `source` names the live source, `promql` holds the
query, and `params` holds `start`, `end` and `step` for a range query, or an optional
`time` for an instant one:

```bash
loom call live.query --data '{
  "calls": [
    {"source": "team/metrics", "promql": "sum by (job) (rate(up[5m]))",
     "params": {"start": "now-1h", "end": "now", "step": "60s"}}
  ]
}'
```

The query takes the enforced matchers and the caps like a template. A query whose
selectors or ranges Loom cannot read reads `refused: sql_refused` with `rule`
`unreadable`, and one past 262,144 characters once the matchers are added reads `rule`
`too_long`; neither is sent.

Loom reads the selectors only to add the matchers, so on a source that enforces none
it reads the query's tokens and ranges alone. Where the source enforces matchers, Loom
reads each selector block as `label op "value"` items alone, so a block holding anything
else, such as `or` between its matchers, is unreadable, as is a keyword where an
expression starts: write a metric named `by` or `offset` as `{__name__="by"}`. A
template is read this way whatever the source enforces, when its spec is set.

An ad hoc call takes no `fields` or `reduce`, and SQL sent to a PromQL source, or PromQL
to a ClickHouse one, reads `refused: param_invalid`.

## Answers

An API error answers `unavailable: upstream_error` with a fixed `class`, never the API's
own text: 401 and 403 are `access_denied`, an `execution` error at a sample or series
limit is `limit`, a query timeout or cancel (`errorType` `timeout` or `canceled`, which
the API answers with 503 or 499) is `timeout`, and a redirect or any other status is
`other`. A 429, or a 503 with `Retry-After` in seconds or as a date, pauses the source's
budget for the wait, at most an hour, and reads `rate_limited` with that pause in
`retry_after_s`; any other 5xx is tried once more. A body past `live_result_max_bytes` reads
`cut_off: bytes`, and a body the server has no room left to hold as it is read reads
`skipped: budget`. A series an enforced matcher contradicts is not returned, and
`rows_total` does not count it; a series without the matcher's label, as after an
aggregation, is kept. A call past `max_series` reads `cut_off: series`: its `rows_total`
counts every series that passed the matchers, while its handle holds only the series
kept, so the handle's `rows_total` and a page's `cut.remaining` count those alone.
