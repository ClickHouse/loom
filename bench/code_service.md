# Reconcile search traffic with recorded work

This reader uses existing, authorized exports. It starts no service, sends
no traffic and makes no provider calls. One report covers the prompt hook's
`code.search` requests for one deployed build, tenant scope, client and
traffic cohort. Keep ordinary calls, exercises and paired studies separate.

## Prepare the register

Use a separate record of the hook's requests taken before their outcomes.
Freeze the build revision, client installation, observation interval, latency
target and minimum sample count before inspecting latency. Use a separate
window for each load level and route. Record the deployment mapping, the
source of the register and the export digests outside the files.

The reader accepts a JSON object with these fields.

| Field                           | Source                                                          |
| ------------------------------- | --------------------------------------------------------------- |
| `build`                         | Full 40 digit Git revision of the serving build                 |
| `scope`                         | Opaque identifier for one authorized organization and namespace |
| `client`                        | Opaque identifier for the client and version                    |
| `traffic`                       | `production`, `exercise` or `study`                             |
| `complete`                      | True only if the independent register covers the whole interval |
| `min_requests`, `target_p95_ms` | Positive integers chosen for this cohort                        |
| `attempts`                      | Array of objects with `attempt` and `requests`                  |

Use distinct opaque identifiers of 64 lowercase hexadecimal digits for each
scope, client, attempt and request. Keep the mapping private. In a study,
use the frozen F attempt IDs. Include empty attempts with `requests: []`.
Each request object holds `request_id` and the requested `connectivity`.
Record `off` for an omitted method. Preserve retries as separate requests.
Do not reconstruct the register from the responses.

## Export the server side

Use a scoped export of [request events](../docs/features/observability/telemetry.md).
Wait for ledger ingestion. Select the interval, organization and namespace
independently. Keep failed calls. Restrict the export to the prompt hook's
consumer and the `code.search` operation. Both plugin packages use the same
consumer label. Check the caller and client installation separately against
an independent deployment record or the grant for that assignment.

Write one JSON object per line. Use the same opaque IDs as the register.

| Fields                                           | Source                                                                 |
| ------------------------------------------------ | ---------------------------------------------------------------------- |
| `scope`, `build`, `client`, `traffic`, `attempt` | Independent deployment, caller and assignment records for this request |
| `request_id`, `operation`, `consumer`, `success` | The ledger row, with the request ID replaced                           |
| `latency_ms`, `unpriced_calls`                   | Integer columns. Use null for an unknown elapsed time                  |
| `upstream_cost_usd`                              | Decimal string with six fractional digits or null for unknown charges  |
| `estimated`                                      | True for estimated cost or unknown model usage                         |
| `connectivity`                                   | `args['connectivity']`, with an absent method recorded as `off`        |
| `out_code_rank`, `out_session_rank`              | The two strings from `args`, empty when absent                         |

Never export the arguments map, credentials, account names, query, code,
paths or raw session IDs. An unlinked event, a reused ID or a disagreement
in the two sources needs investigation. Keep the register incomplete when
attribution is uncertain. The reader checks agreement and cannot verify
the origin of either export.

## Read the report

```sh
PYTHONPATH=$PWD .venv/bin/python bench/code_service.py window.json events.jsonl
```

The report separates missing requests, failed calls, empty attempts and
missing ranking evidence. The ranking states use the [retrieval reader](code_retrieval.md).
`unknown` means the event lacks a usable observation. `unobserved` means the
hook requested a graph method but the server recorded no completed walk or
partial result. A scored candidate does not establish a change in order or
delivery to the model.

The observed p50, p95 and p99 use nearest ranks across all timed requests,
including failures. Check failures separately. The p95 comparison stays null
when a latency is missing, the register is incomplete or the sample is too
small. A short interval cannot establish sustained capacity or host recovery.
A missing, unpriced or estimated charge prevents a total. Server upstream
charges cover this route only. Use [billing reconciliation](code_launch.md)
to include the client, child sessions and operating costs.

For an isolated study only, add `--searches searches.jsonl` to produce
the [paired reader's search records](code_verdict.md#candidate-search-evidence).
Use a fresh path. The command refuses session ranking in the one-prompt study.
A missing observation stays incomplete. Pair the export with independent
client evidence before drawing conclusions about delivered context.
