# Live broker

A live leg is one read of a registered upstream at request time, such as a connected
source's native search ([live-source search](live-source-search.md)). Every leg runs
through one broker, `server/live/app/broker.py`, which gives it a deadline, a breaker, a
share of its org's legs in flight, a span and one audit row. A leg's failure is its own
result: the broker raises nothing to its caller but the caller's own cancellation.

## A run

`broker.run(legs, deadline, reach)` takes the legs of one request, the request's
monotonic deadline and the caller's reach:

1. **Classify.** Every leg is checked before any starts, all checks at once: the caller
   reads the registration's namespace, and the operation's audience when it names one
   (`not_found` otherwise); the reach could be read (`unavailable: reach_unverified`
   otherwise); a caller with no person behind it reaches no connected or on-behalf-of
   registration (`skipped: identity`); the registration passed its checks
   (`unavailable: registration_refused` otherwise). A registration of another org reads
   `not_found`.
2. **Start together.** The admitted legs are started in one event-loop turn, so their
   starts differ by less than 50 ms.
3. **Take a slot.** Each leg takes a slot of its org's share in this process (below). A
   leg over the share waits in arrival order and reads `skipped: budget` once less than
   `live_leg_min_ms` (200 ms) would be left. The wait is a wait on the org's other
   upstream calls, so the request's latency budget leaves it out, as it does the calls
   themselves. Up to `ORG_FLOOR` (4) legs of one request never wait for each other; past
   the process's share, its further legs wait for its own slots.
4. **Ask the breaker.** The registration's breaker in this process refuses a leg while
   open: `unavailable: breaker_open`, with the cooldown left as `retry_after_s`.
5. **Run.** A leg with less than `live_leg_min_ms` left is not started
   (`cut_off: deadline`). Otherwise its runner runs inside a span and under its deadline.
6. **Judge.** One rule (`outcomes.breaker_verdict`) judges every final outcome, returned
   or raised, for the breaker.
7. **Record.** The results, in the order of the legs, join the request's record of live
   legs (`broker.request_legs()`), each leaves one audit row, and each counts once in the
   metrics unless it ran under [private work](#private-work).

`broker.run_service_legs(legs, deadline)` runs Loom's own legs, under no caller: every
namespace is admitted, the context's principal is `service`, the rows are
`live.service_run`, and the results stay out of the request's record.

## Deadlines

The run keeps 50 ms after its last leg for the audit insert and the caller's assembly:
every leg is cut at `cut = deadline − 50 ms`. A leg's runner gets two instants in its
`LegContext`:

- `deadline`: where it stops its upstream call, the earlier of the cut and
  `now + max_execution_s` of the registration;
- `request_deadline`: the broker's own cut of the runner.

They are equal except for a ClickHouse leg, whose runner stops its statement
`CANCEL_WAIT_S` (2 s) before the cut, or half the time left when less, so the statement's
cancel is sent and confirmed before the broker cuts the runner. A runner that ignores its
`deadline` is cut at `request_deadline`, never earlier, and reads `cut_off: deadline`.
At the cut a leg still running gets 100 ms to end by its own deadline, which records its
failure in the breaker; one that does not is cancelled without a wait. A caller's own
cancellation cancels every leg, writes each leg's row, and is re-raised.

## In-flight shares

`live_legs_in_flight_per_org` (32) caps one org's live legs across the deployment. Each
process takes its share, the cap divided by the processes the rate limits count
(replicas × web workers), never below the lower of the cap and `ORG_FLOOR` (4), so a
request can still run 4 legs at once when the processes outnumber the cap. A request's legs
past its process's share wait for its own first ones: at the default cap of 32, a search
of `knowledge_live_search_max_sources` (16) sources runs at most 32 ÷ processes of them at
once, and 4 from 8 processes on. The deployment then runs at most the larger of the cap and
`min(cap, 4) × processes` legs of one org at once; raise the cap with the process count for
a full fan-out on every process.

The shares are counted per process, with no coordination between processes: a slot is
taken and freed on one event loop.

## Breakers

Each process keeps a breaker per registration (`SourceCircuit`, in the bounded cache
`live.breakers`; an evicted breaker restarts closed). It opens after
`live_breaker_failures` (3) failures in a row, refuses for `live_breaker_cooldown_s`
(60 s), then lets one probe through; a leg beside the probe reads `breaker_open` with
`retry_after_s` 1. Both settings are read at each decision.

What counts:

| Outcome                                                                                                                                                                                     | Breaker                     |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------- |
| `searched`, `partial`; `cut_off` at the engine's own bound (`bytes`, `hits`, `series`)                                                                                                      | success                     |
| `cut_off: deadline`; `unavailable: upstream_error` of no class, `timeout` or `other`                                                                                                        | failure                     |
| an `upstream_error` the upstream gave this one request (`unknown_identifier`, `access_denied`, `limit`, `columns_mismatch`), a refusal, a skip, `not_found`, `rate_limited`, a cancellation | no verdict: frees the probe |

Outside [private work](#private-work), each transition is written as a `live.breaker`
audit row with its `from` and `to` states, under the registration's name and namespace as
its latest leg gave them, logged, and counted in `loom.live.breaker_transitions`.

## Spans and audit rows

A leg runs inside a span named after it, `live <operation>` or `live search <source>`,
with `loom.live.engine`, `loom.live.registration` and `loom.live.outcome`. When the span
is recorded, the runner gets its W3C `traceparent` to send upstream; under private work
there is no span and no `traceparent`.

Each leg leaves one `live.leg` audit row (`live.service_run` for Loom's own legs). Its
actor is the caller's writer actor, and `system:live` for Loom's own legs and for a run
without a token; a breaker's `live.breaker` rows are always `system:live`. Its subject
holds ids, counts and digests, never a value, a parameter or a query: `source_id`,
`source_name`, `engine`, `credential_mode`, `operation_id`, `digest` (of the operation
and its parameters, or of the statement), `params_digest`, `state`, `reason`, `rows`,
`bytes`, `rows_read`, `bytes_read`, `remote_query_id`, `elapsed_ms` and `from_cache`. The
rows of one run go in one fail-open insert per namespace, answered once ClickHouse queued
them, and awaited through a shield so a late cancel never drops one.

A leg run under [private work](#private-work) leaves the same row with only the fields
that name its registration and operation (`source_id`, `source_name`, `engine`,
`credential_mode`, `operation_id`, `digest`) and `private: true`.

A leg's row goes to the caller's org; Loom's own legs and a run without a token write to
the registration's. The row of a leg on another org's registration, which read
`not_found`, goes to the caller's org under no namespace, with the fields that name the
registration or an operation of its spec empty (`source_id`, `source_name`, `engine`,
`credential_mode`, `operation_id`, `digest`): that org never learns of the call, the
caller's log holds none of its names, and `leg_states` leaves the row out.

`broker.leg_states(org, namespaces)` reads each registration's state across the
deployment from these rows: its outcomes over the last day, and its breaker, open when
any live process's last transition opened it (a process that stopped beating is left
out). A private leg's row holds no outcome and is left out. Legs in flight are per process
and not served.

## Reach

`LiveReach` is whom a live read answers. Its `principal` is
`server.auth.context.principal_of(auth)`, the one principal-set digest, so no live code
assembles a digest of its own. `admits(namespace, role)` reads the caller's role through
`authz.row_reach`, once per namespace and role for the request, at serve time: legs
classified at once share the read in flight. A grant is never folded into the principal.
An operation's `audience` admits every reader when empty, else a caller holding
`role:writer` or `role:admin` on the namespace, or the caller named by `subject:<s>`.
A reach that cannot be read refuses: a missing or unreadable token, or a role check that
raises, makes every leg read `unavailable: reach_unverified`, and no upstream is called.

## Private work

A request that reads a mirrored or connected source runs as private work, which keeps
what it read out of logs, spans and metrics ([the mirror](document-sources.md#the-mirror)).
Every connected source's native search runs so. A leg run under private work records no
metric, opens no span, sends no `traceparent`, and its failure and breaker log lines are
dropped. Its `live.leg` audit row is its only record, and it names the registration and
the operation alone. The leg's state, reason, counts and time say what a person's own
account answered: [the mirror rule](document-sources.md#access-follows-the-source) keeps a
marked request's work figures and outcome from every reader of the namespace, an
administrator included, so the row holds none of them, and the breaker's transitions,
which say the same, leave no row. What the row keeps is what readers already see: the
actor and time a marked request's own event row shows, and the source, which
`knowledge.source.list` lists to every reader of its namespace.

## Metrics

`loom.live.legs` {`kind`, `state`, `reason`}, `loom.live.leg_duration` (s) {`kind`,
`state`} and `loom.live.breaker_transitions` {`kind`, `state`}; `reason` is a coverage or
refusal reason, empty for none and `other` for anything else, so every attribute is a
closed set ([telemetry](../features/observability/telemetry.md#live-legs)). The alerts
`LoomLiveLegFailing`, `LoomLiveCeilingHits` and `LoomLiveBreakerOpen` read them
([alerts](../operations/alerts.md#loomlivelegfailing)). They count only the legs run
outside [private work](#private-work), so a connected source's search is in none of them,
and its `live.leg` rows hold no outcome.

## Rolling upgrades

The broker adds no table: its rows are audit rows of new event types, which a build
before it never reads. The `knowledge_live_search_*` limits lost their old upper bounds;
raise one past an old bound only after every replica runs this build, since an older
replica refuses the value. A `search.query` request's `live_deadline_ms` is named in
`ignored_args` by a build that does not know it ([rolling upgrades](rolling-upgrades.md)).
