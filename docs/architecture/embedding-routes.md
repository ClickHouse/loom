# Embedding routes

An org admin can point the org's embedding calls at the org's own OpenAI-compatible
endpoint: a GPU host the org runs, or the deployment's hosted model on the org's own key.
The endpoint serves the deployment's embedding model, so the vectors it returns sit in the
same space as every other row and the stored rows keep the deployment's model label. This
page explains which calls a route carries, how Loom verifies an endpoint, what happens
when it fails, and how the route is stored.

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
| An org admin, on its own token | `org.embedding_endpoint`                                                 | Reads the route: URL, whether a key is stored (never the key), the verified spaces, its state and its last error in Loom's own words.                                                          |
| A platform admin               | `/v1/admin/embedding_endpoint.set` (`admit`, `hold`, `release`, `clear`) | Admits the host an org's route may reach, holds or releases the route, or clears its URL and key. Answers the route's host, admission and state: never the URL past its host, nor the key.     |

"On its own token" is `authz.org_reach`: a scoped, delegated or impersonated token, or a
third-party client's session, keeps `org_admin` for the org's other ops but cannot set or
read the route, since the route sends the org's content where its setter picks. Both
changes write an `org.set_embedding_endpoint` audit row in the org, which its admins read.
The key appears in `credentials.list` as kind `embedding_route`.

## Which calls a route carries

The route's scope is what an org admin's org-wide view shows with no grant or label of its
own (`embedding_route.in_scope`). It never carries a reserved name (a mirror, a code
store, a derived shadow, the org layer), a collection, a restricted namespace, a
repository or a namespace with a default label. A namespace whose classification cannot be
read counts as unclassified. Each process reads the repositories of every routed org it
embedded for in one registry statement every `LOOM_EMBEDDING_ROUTE_SCOPE_REFRESH_S`, and
the process that registers a repository drops its org's copy at once.

A call's own scope is the namespaces of the text it carries:

| Call                                                                             | Its scope                                                                                                                                                 |
| -------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A write's embedding (`memory.set`, `memory.bulk_set`, a copy, a knowledge write) | The namespace the row is stored in and the namespaces its label names (`embedding_route.storing`). A row stored in a derived shadow is the shadow's text. |
| A background job's call (`customer.for_org`)                                     | The namespace of the row's attribution.                                                                                                                   |
| A call that names carried text (`endpoint_posture.carrying`)                     | Those namespaces.                                                                                                                                         |
| A search's query (a request's `embed` that names no stored scope)                | None: it always goes to the deployment's embedder and is never held. Its text is the caller's query, which the deployment's language model reads anyway.  |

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

## Verification

A save verifies the endpoint against the deployment's own vectors before it stores the
route (`server/identity/app/embedding_route_verify.py`). Loom sends a short and a long
canary on the query path and on the document path, then a batch of `route_inputs(dim)`
long canaries, which goes out in the requests a routed call cuts it into. Every vector
must reach `LOOM_EMBEDDING_ROUTE_MIN_COSINE` against the deployment embedder's vector of
the same text. The long canaries are cut to the deployment's input limit, so a deployment
model with no stated limit cannot be verified and the save is refused. The canaries are
sent with the org's key, uncached and with no fallback.

A route records the embedding spaces it passed for (`Route.spaces`). The deployment's
current space must pass. A queued provider change's target space is verified too and kept
when it passes, since one URL serves both only when the endpoint answers both model names.
An endpoint that serves one model per server passes for the current space alone: once the
change lands, its route serves nothing until the org admin saves the route again, and with
fallback off the org's rebuild group waits for that save, or for a platform admin to clear
the route.

A save is refused while the deployment requires its inference gateway, for a Bedrock or
Gemini embedder, and under the Postgres authority when content embeds through
`LOOM_CONTENT_EMBEDDING_PROVIDER=compatible`, which no route stands in for.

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
- The vetted address is pinned for 60 seconds, then kept while the host still resolves to
  it; the request names the host for TLS.
- No redirect, no compressed answer, an answer of at most the bytes its vectors need, and
  no header but the org's own key: never the deployment's key, the gateway's bearer or the
  identity headers.
- A process sends a route at most the route's `concurrency` calls at once, which an org
  admin picks up to `LOOM_EMBEDDING_ROUTE_MAX_CONCURRENCY`; a route saved before that
  setting was lowered runs at the setting. Calls are let in in the order they come, so the
  next request of a long send waits behind a call that came before it. A change applies
  from its next call, on the same connections; until the calls that started before it end,
  the two together run at most the larger number at once. The bound is per process: the
  endpoint sees up to that many calls from each web and worker process. A verification's
  requests use a client of their own and wait for no route call.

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

A knowledge write's answer from a routed org ends no hold of the deployment's embedder:
only the deployment's own answer says it is back (`embedding_route.noting`).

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
| `LOOM_EMBEDDING_ROUTE_SCOPE_REFRESH_S`     | How long a process keeps an org's repositories for the route's scope.                     |
| `LOOM_EMBEDDING_ROUTE_ALLOW_LOOPBACK_HTTP` | Lets a platform admin admit a loopback host reached over http, for development and tests. |
| `LOOM_EMBEDDING_ROUTE_BREAKER_FAILURES`    | Failed calls in a row that open a route's breaker.                                        |
| `LOOM_EMBEDDING_ROUTE_BREAKER_OPEN_S`      | How long a breaker stays open.                                                            |
| `LOOM_EMBEDDING_ROUTE_CONNECT_TIMEOUT_S`   | How long a connection has to open.                                                        |
| `LOOM_EMBEDDING_ROUTE_REQUEST_TIMEOUT_S`   | How long a request's call may take.                                                       |
| `LOOM_EMBEDDING_ROUTE_JOB_TIMEOUT_S`       | How long a background job's call may take.                                                |

The [configuration reference](../reference/configuration.md) lists their defaults and
bounds.

## Source entry points

- `server/llm/embedding_route.py`: the copy (`routes`, `route_of`), the scope (`in_scope`,
  `storing`), the choice (`choose`, `held`, `holds_writes`) and the breaker.
- `server/embedding/routed.py`: the send point (`call`, `send`, `cached_many`).
- `server/clients/embedding_route.py`: the vetted, pinned transport (`post`).
- `server/identity/app/embedding_endpoint.py`: the ops and the platform admin's change
  (`handle_org_set_embedding_endpoint`, `admin_set`).
- `server/identity/app/embedding_route_verify.py`: verification (`verify`).
- `server/core/embedding_routes.py`, `server/core/pg_embedding_routes.py`: the store.

## Invariants

- With fallback off, an org's text of the route's scope never reaches the deployment's
  embedding provider: a call the route does not serve refuses instead.
- A search's query is never held by a route.
- A route never changes what a stored vector means: every space it serves passed
  verification against the deployment's vectors, and rows keep the deployment's label.
- One org's route holds no other org's work: holds are per call, job or source, never the
  process's shared embedder hold.
- The endpoint's text never reaches a caller or a log; the key is never returned.

## Related

- [Configure models and API keys](../getting-started/models-and-keys.md#an-orgs-own-embedding-endpoint)
- [Provider reconfiguration](provider-reconfiguration.md)
- [Security](security.md)
