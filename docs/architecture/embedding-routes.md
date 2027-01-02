# Embedding routes

An org admin can point the org's embedding calls at the org's own OpenAI-compatible
endpoint: a GPU host the org runs, or the deployment's hosted model on the org's own key.
The endpoint serves the deployment's embedding model, so the vectors it returns sit in the
same space as every other row and the stored rows keep the deployment's model label. An org
has up to two routes (`role`): `served` stands in for the deployment's embedder, and
`content`, under the Postgres authority, for the content embedder of the org's content
namespaces. This page explains which calls a route carries, how Loom verifies an endpoint,
what happens when it fails, and how the route is stored.

## What moves and what does not

A route moves where an org's embedding calls run. It never moves what the vectors mean,
and it moves nothing else:

> Embedding calls of these namespaces go to your endpoint. The deployment's language model
> still reads their content and your queries.

The read of a route (`org.embedding_endpoint`) returns that sentence as its `note`.

## Operations

| Who                            | Operation                                                                | What it does                                                                                                                                                                                   |
| ------------------------------ | ------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| An org admin, on its own token | `org.set_embedding_endpoint`                                             | Sets the route's URL, key, fallback and concurrency once a verification passed, or clears it with an empty `base_url`. Over HTTP and the SDKs only: MCP refuses an op that takes a credential. |
| An org admin, on its own token | `org.embedding_endpoint`                                                 | Reads the route: URL, whether a key is stored (never the key), the verified spaces, its state, its last error in Loom's own words, its `generation` and who last set or cleared it.            |
| A platform admin               | `/v1/admin/embedding_endpoint.set` (`admit`, `hold`, `release`, `clear`) | Admits the host an org's route may reach, holds or releases the route, or clears its URL and key. Answers the route's host, admission and state: never the URL past its host, nor the key.     |

"On its own token" is `authz.org_reach`: a scoped, delegated or impersonated token, or a
third-party client's session, keeps `org_admin` for the org's other ops but cannot set or
read the route, since the route sends the org's content where its setter picks. Both
changes write an `org.set_embedding_endpoint` audit row in the org, which its admins read.
The key appears in `credentials.list` as kind `embedding_route`.

A save takes the `generation` its caller read (`expected_generation`) and answers 409
`PRECONDITION_FAILED` (reason `embedding_route_changed`) with nothing stored when the route
moved since: a platform admin's clear, another save of a URL or key, or a recheck that
failed or verified another space. It answers the same when the route moves while it verifies
the endpoint, whether or not its caller sent one, so a clear that lands meanwhile stays
cleared and its key does not come back; a hold or a release that lands meanwhile moves no
generation, and the save keeps it. The dashboard's panel sends what it read and reads the
route again on that answer. Who last set or cleared the route, and when (`updated_by`,
`updated_at`), moves only with an org admin's save or clear: a call's failure, a recheck and
a platform admin's change leave both as they are.

## Which calls a route carries

The route's scope is what an org admin's org-wide view shows with no grant or label of its
own (`embedding_route.in_scope`). It never carries a reserved name (a mirror, a code store,
a derived shadow, the org layer). It carries a collection, a restricted namespace, a
repository or a namespace with a default label only once the namespace's own admin opted it
in for the route's host ([opting in](#opting-in)). A namespace whose classification cannot
be read counts as unclassified. Each process reads the repositories and opt-ins of every
routed org it embedded for in one statement each every
`LOOM_EMBEDDING_ROUTE_SCOPE_REFRESH_S`; it reads an org new to its copy at that org's first
call, and again at the next refresh when that read fails. The process that registers a
repository or writes an opt-in drops its org's copy at once, and a read already running then
keeps nothing it read.

A call's own scope is the namespaces of the text it carries:

| Call                                                                                                                                   | Its scope                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| -------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A write's embedding (`memory.set`, `memory.bulk_set`, a copy, a knowledge write)                                                       | The namespace the row is stored in and the namespaces its label names (`embedding_route.storing`). A row stored in a derived shadow is the shadow's text.                                                                                                                                                                                                                                                                                           |
| A background job's call (`customer.for_org`)                                                                                           | The namespace of the row's attribution.                                                                                                                                                                                                                                                                                                                                                                                                             |
| A call that names carried text (`endpoint_posture.carrying`)                                                                           | Those namespaces.                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| A read that embeds stored text (an instruction plan's close-match check, a capture's durable check, a skill check's description match) | The namespace the text is stored in (`embedding_route.storing`). A plan makes one call per namespace its rules are stored in, with their rows' label removals, and sends the client's startup lines in the call of the plan's first namespace, the first the request names, alone when none of its rules is stored there, whichever rule ranks first. A skill check sends the checked description and the built-in skills' in its namespace's call. |
| A search's query (`embedding_route.reading`)                                                                                           | The namespaces the search reads; unnamed when it fans out or reads a reach it does not list (a task's taken-up namespaces, a person's private notes, a marked audience).                                                                                                                                                                                                                                                                            |

A call is routed when every namespace of its scope is in the route's scope and the route
serves the embedder's space. It goes to the deployment's embedder when none is. A call of
mixed or unnamed scope, and any call the route does not serve or answer, goes to the
deployment's embedder when the route's fallback is on and refuses with
`EMBEDDING_ROUTE_HELD` when it is off (`embedding_route.choose`). A batch of a routed org
keeps each namespace's rows in a call of their own (`customer.groups`), so each call is
wholly inside the route's scope or outside it. `memory.bulk_set` embeds the rows it stores
in a derived shadow in a call apart from its target's for the same reason.

The document helpers of `server/embedding/documents.py` (`document_vectors`,
`document_vector`, `embed_shrinking`) take where the text is stored
(`embedding_route.Stored`) as a required argument, so every write path that embeds through
them names its namespace; a request's call that names none is held with fallback off.
Every other `embed_many` call outside the embedders names its namespaces where it is made,
or is listed in `tests/unit/test_embed_scope_census.py` with where its caller names them.

A search's query is never held. It goes to the route only when every namespace the search
reads is in the route's scope, and to the deployment's embedder otherwise, while the copy of
the routes is unread, and when the route does not answer within half of
`LOOM_MEMORY_SEARCH_EMBED_BOUND_S`, so the deployment still answers inside the search's
bound. A query that runs out of that short wait counts neither toward the route's breaker
nor as its last error: the route may still answer the longer calls of stored text in time.
After `LOOM_EMBEDDING_ROUTE_BREAKER_FAILURES` such queries in a row, that process's searches
go to the deployment's embedder for `LOOM_EMBEDDING_ROUTE_BREAKER_OPEN_S`, and again after
each late query past that until one is answered, so a route that stops answering does not
slow each search until a recheck fails it. A query's text is the caller's, which the
deployment's language model reads anyway. A search of code, of the tracker or of the
namespace catalog names no reads, so its query goes to the deployment's embedder.

### Opting in

A namespace the route does not carry by default (a collection, a restricted namespace, a
repository, a namespace with a default label) joins the route's scope when its own admin
sets `embedding_route_host` to the route's host (`namespace.register`, or
`collection.settings_set` for a collection). The write passes the namespace's gate at admin
without an org admin's org-wide reach (`embedding_route_opt_in.admit`), so the org admin who
sets the route cannot opt in a namespace it does not administer itself. A route moved to
another host stops carrying the namespace until its admin opts in again; `''` opts out. A
reserved name, and a namespace the route carries anyway, take no opt-in (422); a
`namespace.register` that restricts a namespace or gives it a default label may carry its
opt-in too. The process that writes it reads the org's scope again at once; the others
within `LOOM_EMBEDDING_ROUTE_SCOPE_REFRESH_S`, which bounds how long an opt-out still routes
there. The column is written once every live process runs its migration, since an older
build's `namespace.register` drops it (rule 1152 of
[rolling upgrades](rolling-upgrades.md)).

## Verification

A save verifies the endpoint against the deployment's own vectors before it stores the
route (`server/identity/app/embedding_route_verify.py`). Loom sends a short and a long
canary on the query path and on the document path, then, once those pass, a batch of
`route_inputs(dim)` long canaries, which goes out in the requests a routed call cuts it
into. Every vector must reach `LOOM_EMBEDDING_ROUTE_MIN_COSINE` against the deployment
embedder's vector of the same text. The long canaries are cut to the deployment's input
limit, so a deployment model with no stated limit cannot be verified and the save is
refused. The canaries are sent with the org's key, uncached and with no fallback.

A route records the embedding spaces it passed for (`Route.spaces`). The deployment's
current space must pass. A queued provider change's target space is verified too and kept
when it passes, since one URL serves both only when the endpoint answers both model names.
An endpoint that serves one model per server passes for the current space alone: once the
change lands, its route serves nothing until the org admin saves the route again or the
recheck passes it, and with fallback off the org's rebuild group waits for that, or for a
platform admin to clear the route. Health names those orgs
(`embedding_route_rebuild_waiting`) to a platform admin.

A content route is verified per model (`embedding_route_verify.spaces_to_verify`): the
content model must pass on both paths, and during a content model switch the previous model
is verified on the query path alone, since its chunks are only searched; a route that fails
it keeps serving the new model, and the previous model's queries go to the deployment.

A save is refused while the deployment requires its inference gateway and for a Bedrock or
Gemini embedder; a content route also needs the Postgres authority, content embedding
through `LOOM_CONTENT_EMBEDDING_PROVIDER=compatible` and a stated
`LOOM_CONTENT_EMBEDDING_MAX_INPUT_TOKENS`.

### Rechecks

The `embedding_route_recheck` worker verifies every route again, as a save does, with its
stored key: every `LOOM_EMBEDDING_ROUTE_RECHECK_INTERVAL_S`, and within a minute of a change
to the spaces its role serves (a queued provider change, a content model switch). A route
whose last check failed is checked again a minute later, then twice as long after each
failure in a row, up to the interval. A recheck sends the full batch of long canaries only
for a space the route does not serve yet, or while a call's failure is stored, since a call
may fail on a request the size of the batch's (an endpoint whose batch limit dropped answers
413), and every check sends it only once the short and long canaries passed, so a failing
route costs its org a few canaries a check. A check that finds the same spaces moves
nothing, so the org's cached vectors stay, and clears only a check's own failure: a call's
stays until a call is answered or the route is saved, so the route reads `failing` while its
calls fail. A failure stores the spaces the route still passes and the failure as its last
error, and moves the route's generation; the route then serves nothing in a space it failed,
and Health lists it (`embedding_route_failing`), naming the org to a platform admin alone,
since `/v1/health` answers anyone.

## Requests to the endpoint

Every routable embedder (OpenAI, compatible, local, the deterministic test embedder)
prepares its texts as it always does and sends them from one place, `routed.send`
(`server/embedding/routed.py`). A routed call goes out in requests of at most
`route_inputs(dim)` inputs, sized so one answer stays near 3 MiB (32 inputs at 3,072
dimensions, 256 at 384), and within the deployment embedder's own per-request bounds on
inputs and tokens (32 inputs for a compatible deployment embedder).
Each request names the model and the `dimensions` the deployment embedder sends.

An org admin's URL is tenant input (`server/clients/embedding_route.py`):

- https only, one host spelling, no credentials, query or fragment.
- A public host is reached only at a public address, and under `outbound_hosts_mode`
  enforce only when the allowlist or a platform admin's admission for the org lists it.
- A private host is reached only when a platform admin admitted it for the org with the
  address ranges it approved, inside RFC 1918 or unique local space, and no two orgs'
  ranges overlap. Loopback is admitted only under
  `LOOM_EMBEDDING_ROUTE_ALLOW_LOOPBACK_HTTP`, for development and tests, and plain http
  only to a loopback address of such a host.
- Each route pins the address vetted against its own admission for 60 seconds, then keeps
  it while the host still resolves to it; the request names the host for TLS. A changed
  admission is vetted again at the route's next call, so a revoked or narrowed one holds
  once the routes' copy reads it.
- No redirect, no compressed answer, an answer of at most the bytes its vectors need, and
  no header but the org's own key: never the deployment's key, the gateway's bearer or the
  identity headers.
- A process sends a route at most the route's `concurrency` calls at once, which an org
  admin picks up to `LOOM_EMBEDDING_ROUTE_MAX_CONCURRENCY`; a route saved before that
  setting was lowered runs at the setting. Calls are admitted in arrival order, so the next
  request of a long send waits behind a call that came before it. A change applies from its
  next call, on the same connections; until the calls that started before it end, the two
  together run at most the larger number at once. The bound is per process: the endpoint
  sees up to that many calls from each process sending its calls. The bulk of a route's
  calls comes from the embedding worker and the drain, which run in one or a few processes,
  so a fleet-wide split would leave each of them a small share of the endpoint; an endpoint
  that takes fewer calls answers 429, or 503 with `Retry-After`, which Loom treats as
  back-pressure. A verification's requests use a client of their own and take no place in
  the route's concurrency, but wait behind route calls for a reply buffer, below.
- A process holds at most `LOOM_EMBEDDING_ROUTE_REPLY_BUFFER_MB` of route replies at once,
  each up to about 3.2 MB. A call that finds no room within its timeout, or that spent most
  of its timeout waiting for it, is held as back-pressure, never counted against the route.
  A verification the endpoint asks to wait, or that finds no room, decides nothing: a save
  answers 503 `OVERLOADED` (reason `embedding_route_busy`) with nothing stored, and a
  recheck leaves the route as it is and checks it again a pass later, then twice as long
  after each busy check in a row, up to the interval.

The process cache keys a routed vector by the route's own model (`Route.cache_model`: the
org, the URL, the space and the route's generation), so a vector an earlier URL or key
returned is never served again.

## Failure policy

Nothing is retried at the route. A request call waits at most
`LOOM_EMBEDDING_ROUTE_REQUEST_TIMEOUT_S`, a background job's call
`LOOM_EMBEDDING_ROUTE_JOB_TIMEOUT_S`. A route that fails
`LOOM_EMBEDDING_ROUTE_BREAKER_FAILURES` calls in a row opens its breaker in that process
for `LOOM_EMBEDDING_ROUTE_BREAKER_OPEN_S`; then one call tries it again. A 429, or a 503
with `Retry-After` in seconds or as a date, is the org's compute asking to wait: it holds
the call for that long and does not count against the breaker. A process stores the last
failure in Loom's own words (a status, a kind), never the endpoint's text, at most once a
minute. An answer clears it: at once in the process that stored it, and in any other at
most once a minute while its copy of the routes shows one. The read's state is `failing`
while one is stored.

With fallback on, what the route did not embed goes to the deployment's embedder in the
same call. With fallback off (the default), nothing is sent there:

| Path                                | A held call                                                                                                                                            |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `memory.set`                        | Embeds before it answers when the org's route has fallback off, so the write answers 503 `EMBEDDING_ROUTE_HELD` with `Retry-After` and stores nothing. |
| `memory.bulk_set`, knowledge writes | Embed before they store, so the write answers 503 and stores nothing.                                                                                  |
| A knowledge ingest job              | Goes back to pending until the route's wait ends, its attempt given back. No other org's jobs wait.                                                    |
| A source sync turn                  | Stops with the source held for the route's wait, no item charged. The process's shared embedder hold, which every org's passes read, stays off.        |
| The embedding worker                | Leaves the rows for a later pass, as for any held model call.                                                                                          |
| The extraction worker               | Marks the replay `held` for the route's wait, no attempt spent; while a probe finds the route not serving, its other replays make no model call.       |
| The embedding drain                 | Leaves the chunks queued for a later pass.                                                                                                             |

A knowledge write's answer from a routed org ends no hold of the deployment's embedder:
only the deployment's own answer says it is back (`embedding_route.noting`).

### Route lanes

A slow or dead route must not stall the deployment's own work, so the two background jobs
give routed calls a lane of their own beside the deployment's calls:

- The embedding worker asks for each group's route before it dispatches
  (`embedding_route.lane_of`) and sends a routed group in parts of one route request, each
  route up to its concurrency at once, the routes taking turns for the process's reply
  buffers. Both lanes stop starting calls at half the pass's deadline and are cut at three
  quarters.
- The content drain hands a routed group to the turn's lane as it picks it and keeps
  picking; an org whose route for any role its next chunk's models need has no call free is
  passed over until one frees, so a routed org drains at its route's pace. A model's role
  follows from the model: the content endpoint's goes to the `content` route, a prefix of
  the served model to the `served` one. A group is one namespace's chunks with their models
  of one route role, each sized and bounded by its own route: a chunk whose two models of a
  switch go through the org's two routes, or a route and the deployment's embedder, is sent
  and lands once in each, so neither waits on the other. A route call still running when the
  turn ends is cut, its chunks left queued; what the part's calls brought back before it
  still lands.

Inside a lane (`embedding_route.isolating`), a route that does not answer raises
`ProviderUnavailableError` instead of a hold. The worker then probes the route with its own
`Outage`: an answered probe isolates the texts the route failed, each held with no attempt
spent; an unanswered one stops that route's calls for the pass and opens its breaker
(`embedding_route.went_down`). A probe the deployment's embedder leaves unanswered, for
calls the route did not take with its fallback on, stops the route's calls for the pass and
blames the route for nothing. A route's failure leaves its own rows or chunks for a later
pass and never ends the pass for the deployment's calls.

## Copies, staleness and modes

Each process keeps a copy of every route on the model-call switch's cadence and staleness
bound (`LOOM_MODEL_CALLS_POLICY_REFRESH_SECONDS`,
`LOOM_MODEL_CALLS_POLICY_MAX_STALE_SECONDS`). While the copy is unread or too old, every
call that carries stored text waits (`SwitchUnread`), since no process could tell a routed
org from another, and `memory.set` embeds before it answers; a search's query still goes
to the deployment's embedder. A change by either admin re-reads the copy in the process
that made it.

`loom.org_embedding_endpoints` holds one row per (org, role)
(`server/core/embedding_routes.py`): under ClickHouse alone a
`ReplacingMergeTree(version)`, under the Postgres authority a Postgres table of the same
columns (`server/core/pg_embedding_routes.py`), which the first boot copies from
ClickHouse (`table_copied:org_embedding_endpoints`). The key is sealed (purpose
`org_embedding_endpoints.key`); a key no sealing root opens serves nothing. Org deletion
deletes the rows. An instance export leaves them behind: the key is sealed under the
source deployment's root and the host admitted by its platform admins, so the target's org
admin sets the route again. A cell move reseals the key.

## Metering and budgets

A routed call's tokens are reported under the deployment model's name marked
`org-endpoint:` at no cost (`cost_accumulator.report_embed`), so the usage meter shows
them apart from the deployment's spend. The embedding drain's per-org daily token budget
([fair shares and budgets](content-shards.md#fair-shares-and-budgets)) counts routed
tokens like any other: it bounds how much content is embedded, wherever the calls run.

## Settings

| Setting                                    | What it bounds                                                                            |
| ------------------------------------------ | ----------------------------------------------------------------------------------------- |
| `LOOM_EMBEDDING_ROUTE_MIN_COSINE`          | The least cosine a verification canary must reach.                                        |
| `LOOM_EMBEDDING_ROUTE_MAX_CONCURRENCY`     | The most calls at once a process sends one route; an org admin picks up to it.            |
| `LOOM_EMBEDDING_ROUTE_SCOPE_REFRESH_S`     | How long a process keeps an org's repositories and opt-ins for the route's scope.         |
| `LOOM_EMBEDDING_ROUTE_REPLY_BUFFER_MB`     | The route replies a process holds at once, about 3.2 MB each.                             |
| `LOOM_EMBEDDING_ROUTE_RECHECK_INTERVAL_S`  | How often the recheck worker verifies a route that passed.                                |
| `LOOM_EMBEDDING_ROUTE_ALLOW_LOOPBACK_HTTP` | Lets a platform admin admit a loopback host reached over http, for development and tests. |
| `LOOM_EMBEDDING_ROUTE_BREAKER_FAILURES`    | Failed calls, or late search queries, in a row that open a route's breaker or skip it.    |
| `LOOM_EMBEDDING_ROUTE_BREAKER_OPEN_S`      | How long a breaker stays open.                                                            |
| `LOOM_EMBEDDING_ROUTE_CONNECT_TIMEOUT_S`   | How long a connection has to open.                                                        |
| `LOOM_EMBEDDING_ROUTE_REQUEST_TIMEOUT_S`   | How long a request's call may take.                                                       |
| `LOOM_EMBEDDING_ROUTE_JOB_TIMEOUT_S`       | How long a background job's call may take.                                                |

The [configuration reference](../reference/configuration.md) lists their defaults and
bounds.

## Source entry points

- `server/llm/embedding_route.py`: the copy (`routes`, `route_of`), the scope (`in_scope`,
  `storing`, `reading`), the choice (`choose`, `held`, `holds_writes`), the lanes
  (`lane_of`, `isolating`) and the breaker.
- `server/embedding/routed.py`: the send point (`call`, `send`, `cached_many`).
- `server/clients/embedding_route.py`: the vetted, pinned transport (`post`).
- `server/identity/app/embedding_endpoint.py`: the ops and the platform admin's change
  (`handle_org_set_embedding_endpoint`, `admin_set`).
- `server/identity/app/embedding_route_verify.py`: verification (`verify`, `verify_spaces`).
- `server/identity/workers/embedding_route_recheck.py`: the recheck worker.
- `server/identity/app/embedding_route_opt_in.py`: a namespace's opt-in.
- `server/memory/workers/embedding.py` (`_route_lane`),
  `server/knowledge/app/embed_drain.py` (`_Lane`): the route lanes.
- `server/core/embedding_routes.py`, `server/core/pg_embedding_routes.py`: the store.

## Invariants

- With fallback off, an org's text of the route's scope never reaches the deployment's
  embedding provider: a call the route does not serve refuses instead.
- A search's query is never held by a route, and reaches it only when every namespace the
  search reads is in the route's scope.
- A namespace outside the route's default scope reaches it only with its own admin's opt-in
  for the route's host.
- A route never changes what a stored vector means: every space it serves passed
  verification against the deployment's vectors, and rows keep the deployment's label.
- One org's route holds no other org's work: holds are per call, job or source, never the
  process's shared embedder hold.
- The endpoint's text never reaches a caller or a log; the key is never returned.

## Related

- [Configure models and API keys](../getting-started/models-and-keys.md#an-orgs-own-embedding-endpoint)
- [Run embedding on a GPU host](../operations/embedding-on-a-gpu-host.md)
- [Provider reconfiguration](provider-reconfiguration.md)
- [Security](security.md)
