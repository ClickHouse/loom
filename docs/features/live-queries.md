# Live queries

`live.query` runs the approved operations of a namespace's live sources and answers their
current rows. A namespace admin registers a live source and approves its spec
([register another ClickHouse](../guides/live-clickhouse-registration.md)); a reader of the
namespace then calls the spec's operations by name, with typed parameters. One request
holds up to 16 calls. They run in parallel, through the [live broker](../architecture/live-broker.md),
and answer in request order, each with its own `status`. The op is experimental.

## Call an operation

Each call names one operation as `<namespace>/<live source>/<operation>`, the `address`
that `live.source.list` shows, with `params` matching its declared parameters:

```bash
loom call live.query --data '{
  "calls": [
    {"op": "analytics/events/errors_by_service",
     "params": {"start": "now-1h", "end": "now", "service": "checkout"}},
    {"op": "analytics/events/errors_by_service",
     "params": {"start": "now-1d", "end": "now"}, "fields": ["n"]}
  ]
}'
```

A call can also send:

- `id`, a label echoed on its answer (`c<position>` when unset);
- `fields`, the columns to return in this order (every declared column when unset).

The request can send `deadline_ms`, the longest it waits for its calls, and `max_age_s`,
the oldest cached result a call may be answered from (0 reads the source).

Parameters keep their JSON types: the string `"10"` is not an int, and is refused. A time
is `now`, `now-1h` or `now+2d` (units `s`, `m`, `h`, `d`, `w`), or an ISO 8601 time with
`Z` or an offset. Values are sent to the source as bound query parameters, never in the
statement's text, so a value that looks like SQL matches only itself.

## Answers

An answered call reads `status: ok` with:

- `columns`, the (name, type) of each column, and `rows`, one object per row;
- `row_count`, and `rows_total` when every row was read, or `rows_total_at_least` and
  `truncated` when reading stopped at a bound;
- `as_of`, when the source read the rows, and `operation_digest`, the digest of the
  operation and its bound parameters;
- `stats`: `elapsed_ms` and `upstream_calls`.

Rows come as JSON values by column type: a `Decimal` as its exact text, a 64-bit or wider
integer as a number within ±(2^53 − 1) and as its decimal text past that, a float as a
number (`null` for one that is not finite), a `DateTime` or `DateTime64` as UTC ISO 8601
with `Z`, and arrays, tuples and maps by their element types.

A call that does not answer `ok` says why in `reason`, a fixed word, and how to fix it in
`rewrite`, whose `text` is one sentence for a person and whose other keys are for an agent.
No answer holds the source's own error text, host or user. The request's `request_id` is
in every answer.

| `status`       | `reason`                  | `rewrite`                                                                                                | What to do                                                                                                                                                                                                                                                   |
| -------------- | ------------------------- | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `not_found`    | `unknown_operation`       | `operations`: up to five close matches the caller can call, each with its parameters and an example call | Use one of the matches, or check the address.                                                                                                                                                                                                                |
| `refused`      | `param_invalid`           | `param`, `schema`, `value`                                                                               | Send the parameter as its schema says. `param` is `fields` for a column the operation does not answer.                                                                                                                                                       |
| `refused`      | `required_filter_missing` | `param`, `schema`, `value`                                                                               | Narrow the time range that starts at `param`.                                                                                                                                                                                                                |
| `unavailable`  | `upstream_error`          | `class`, `identifier`                                                                                    | `class` is `unknown_identifier`, `access_denied`, `timeout`, `limit`, `columns_mismatch` (the source's columns no longer match the approved spec) or `other`; `identifier` names the column, parameter or table at fault when it is one the source declares. |
| `unavailable`  | `breaker_open`            |                                                                                                          | Retry after `retry_after_s`: the source failed repeatedly.                                                                                                                                                                                                   |
| `unavailable`  | `registration_refused`    |                                                                                                          | A namespace admin fixes the source's checks or approves its spec.                                                                                                                                                                                            |
| `unavailable`  | `reach_unverified`        |                                                                                                          | Retry: Loom could not check your access.                                                                                                                                                                                                                     |
| `unavailable`  |                           |                                                                                                          | Retry: the store that counts the source's calls did not answer, so nothing was sent.                                                                                                                                                                         |
| `rate_limited` |                           |                                                                                                          | Retry after `retry_after_s`.                                                                                                                                                                                                                                 |
| `cut_off`      | `deadline` or `bytes`     |                                                                                                          | Ask for a longer `deadline_ms`, fewer `fields` or a narrower call. A call cut at `bytes` keeps the rows read.                                                                                                                                                |
| `skipped`      | `budget`                  |                                                                                                          | Retry, or send fewer calls at once: the call waited until its deadline for a slot among the calls in flight, or the server held as many live rows as it may ([limits](#limits)).                                                                             |

An address in a namespace you cannot read answers exactly as one that names nothing:
`not_found`, with close matches drawn only from the namespaces you read. Close matches are
listed for the first four distinct addresses of a request. Past 512 operations you can
call, they come from the sources whose address is nearest the one sent. A call whose close
matches cannot be read answers its sentence alone.

## What the source sees

Every statement Loom sends to a source carries, in the source's `system.query_log`:

- a query id, `loom_<request id>_<nonce>_<call position>_<attempt>_<part>`, where the
  nonce is 8 hex drawn for each attempt, so a retried or repeated request id never reuses
  a query id, and `part` is `run`. A statement of Loom's own work reads `svc` as its
  request id, and a checklist statement reads `loom_check_<32 hex>_<part>`;
- a `log_comment`, `{"loom_request": "<request id>", "op": "<address>", "principal": "<tag>"}`;
- a `quota_key`, the same tag: a keyed hash of the caller's principal set, so a quota on
  the source can count callers apart without learning who they are;
- the parameter values, as the source's log keeps any statement's parameters.

## Limits

| Setting                     | Default | Bounds                                                                      |
| --------------------------- | ------- | --------------------------------------------------------------------------- |
| `live_query_max_calls`      | 16      | Calls in one request; more answers 422 with `reason` `limit_exceeded`.      |
| `live_query_deadline_s`     | 30      | The wait of a request that sends no `deadline_ms`.                          |
| `live_query_deadline_max_s` | 120     | The longest wait; a longer `deadline_ms` is lowered and named in `applied`. |
| `live_result_max_bytes`     | 64 MiB  | Row JSON one call reads; reading stops there with `cut_off: bytes`.         |

The Python and TypeScript SDKs wait 130 s for this op; a deadline above 125 s needs a
longer client timeout.

Each server process runs a share of `live_legs_in_flight_per_org` calls of one org at
once, and at most a live source's `limits.max_in_flight` calls on it. A call over either
waits for a slot until its deadline, then reads `skipped: budget`. Each process also holds
at most a 32nd of its memory share of live rows across its requests (at least 8 MiB, at
most 128 MiB), a row still being read included. A call that finds it full before its first
row reads `skipped: budget`, and one that finds it full later reads `cut_off: bytes` with
the rows it kept.

## Where to use it

- `live.query` ([reference](../reference/operations/live.md#livequery)): call approved
  live operations with `loom call live.query`, or over MCP through `loom_op`.
