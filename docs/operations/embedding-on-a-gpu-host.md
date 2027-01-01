# Run embedding on a GPU host

Embedding is the heaviest model work of document and connector ingestion, and it can run
on a GPU host apart from the Loom servers. This page sets that up for the whole deployment,
or for one org on the org's own compute, says what a platform admin admits for an org's
host, private address ranges included, and how routed tokens count against the embedding
budgets.

## Choose the scope

| Scope                | Who sets it                    | The host serves                                             | Stored vectors                                          |
| -------------------- | ------------------------------ | ----------------------------------------------------------- | ------------------------------------------------------- |
| The whole deployment | The operator, in settings      | The deployment's embedding model, chosen there              | A new model is a new embedding space: a rebuild         |
| One org              | An org admin, on its own token | The deployment's embedding model, under the same model name | Unchanged: Loom checks the host against its own vectors |

The deployment-wide host carries every org's embedding calls. An org's host carries only
that org's calls, on the org's GPU or under the org's own key for the deployment's hosted
model. Only embedding calls move either way: the deployment's language model still reads
the content and the queries.

## The whole deployment

Serve the embedding model on the GPU host behind the OpenAI embeddings wire format, then
point the deployment's embedder at it:

```dotenv
LOOM_EMBEDDING_PROVIDER=compatible
LOOM_EMBEDDING_BASE_URL=https://gpu-embed.internal.example/v1
LOOM_EMBEDDING_MODEL=<the model name the server answers as>
LOOM_EMBEDDING_DIM=<the model's native width>
# Only when the server asks for a key:
LOOM_EMBEDDING_API_KEY=<key>
# The tokens one input may hold, as the server runs the model:
LOOM_EMBEDDING_MAX_INPUT_TOKENS=8192
```

- State the input limit the server runs the model with, not the model card's: Loom keeps
  each input within 0.8 of it, and a server that cuts a longer input embeds only its head
  ([input limits](../architecture/llm-architecture.md#input-limits)). An org's own
  endpoint can be set only while the limit is stated.
- A host reached over plain HTTP, or with no key, gets no call for a restricted namespace
  until `LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED` lists it with a reason
  ([model endpoint posture](../architecture/security.md#model-endpoint-posture)).
- Under `LOOM_OUTBOUND_HOSTS_MODE=enforce`, the host is listed by its setting while
  `LOOM_OUTBOUND_HOSTS_IMPLICIT` is true, and must be in `LOOM_OUTBOUND_HOSTS_ALLOWLIST`
  otherwise.
- Another model, or the same model at another width, is a new embedding space: stored
  vectors are rebuilt
  ([changing the embedder](../architecture/llm-architecture.md#changing-the-embedder)).

Under the Postgres authority, content namespaces can embed at a host of their own:
`LOOM_CONTENT_EMBEDDING_PROVIDER=compatible` with `LOOM_CONTENT_EMBEDDING_BASE_URL`,
`LOOM_CONTENT_EMBEDDING_MODEL` and `LOOM_CONTENT_EMBEDDING_MAX_INPUT_TOKENS`
([the content embedder](../architecture/content-shards.md#the-content-embedder)). The Helm
chart runs such a host on a GPU node ([content embedder](kubernetes.md#content-embedder)).

## One org's own host

An org's host serves the model the deployment embeds with, so its vectors land in the
same space as every other row and nothing is rebuilt. A Bedrock or Gemini embedder, a
compatible embedder with no stated input limit and a required inference gateway take no
org host.

### 1. Serve the deployment's model

Settings › Models & keys › **Embedding endpoint** shows the org admin the model to serve
and its width; `org.embedding_endpoint` answers them as `model` and `dims`. The server must:

- answer the OpenAI embeddings request at `<root>/embeddings` as that model name: for a
  local deployment model, `local:<alias>` (`local:bge-small` for the stock `local`), so
  start the model server with that served name;
- return vectors of that width;
- take inputs as long as the deployment's input limit without cutting them: Loom tests the
  host with texts that reach the limit, and a server that runs the model with a shorter
  maximum sequence length fails the test.

With the deployment's hosted OpenAI model, the endpoint is OpenAI's own API root with the
org's key.

### 2. Admit the host

A platform admin admits the host for the org. A private host, and under
`LOOM_OUTBOUND_HOSTS_MODE=enforce` a host off the allowlist, is reached only once admitted:

```bash
curl -s -X POST "$LOOM_URL/v1/admin/embedding_endpoint.set" \
  -H "Authorization: Bearer $PLATFORM_ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "action": "admit", "host": "gpu.acme.internal",
       "private": true, "ranges": ["10.40.0.0/16"], "reason": "acme GPU pool"}'
```

- `private` hosts are reached only at addresses inside `ranges`: CIDRs inside RFC 1918 or
  unique local space, never loopback, link-local or an instance-metadata address. A range
  that overlaps one admitted for another org is refused, so an org whose host's name moves
  cannot reach another org's private endpoint. Loom resolves the name again every 60
  seconds, and an address outside the ranges gets nothing.
- A public host is reached at a public address alone, pinned for 60 seconds.
- `LOOM_EMBEDDING_ROUTE_ALLOW_LOOPBACK_HTTP=true` lets an admission name a loopback range
  and the endpoint use plain HTTP to it, for development and tests only.
- `"action": "hold"` stops the org's endpoint until `"release"`; `"clear"` drops its URL
  and key, so the org's calls return to the deployment's provider. The platform admin
  never sets the URL and reads only its host. Each change writes an audit row in the org.

### 3. Set the endpoint

The org admin opens Settings › Models & keys › **Embedding endpoint** and chooses
**Set…**: the endpoint's API root, its key, the calls each Loom process sends it at once
and the fallback. **Test & save** stores the endpoint only once it passes the test against
the deployment's own vectors; **Test** runs the test again on the saved endpoint, and
**Clear** removes it. The same is `org.set_embedding_endpoint` over HTTP or an SDK ([an
org's own embedding
endpoint](../getting-started/models-and-keys.md#an-orgs-own-embedding-endpoint)).

With the fallback off, the default, the org's stored text never goes to the deployment's
embedding provider: while the endpoint does not answer, a write that embeds before it
stores, such as `memory.set`, answers 503 `EMBEDDING_ROUTE_HELD` for the agent to retry,
and background work waits ([failure
policy](../architecture/embedding-routes.md#failure-policy)). With it on, the deployment's
provider embeds what the endpoint does not. A search's query embeds at the deployment's
provider whenever the endpoint does not serve it. Collections, restricted
namespaces, repositories and namespaces with a default label stay on the deployment's
provider until their own admin opts them in for the host ([which calls a route
carries](../architecture/embedding-routes.md#which-calls-a-route-carries)).

Where content namespaces embed at a host of their own
(`LOOM_CONTENT_EMBEDDING_PROVIDER=compatible` under the Postgres authority), their
documents need a second endpoint serving the content model: Settings › Models & keys
shows a **Content embedding endpoint** under the first (`"role": "content"` over the
API). Without it, the content namespaces' chunks embed at the deployment's content
endpoint.

### 4. Watch it

- The `embedding_route_recheck` worker tests every endpoint again every
  `LOOM_EMBEDDING_ROUTE_RECHECK_INTERVAL_S` and when a model change is queued. A failure
  shows the endpoint as failing in the panel and in Health (`embedding_route_failing`).
- A queued model change needs the org's host to serve the target model too. Until it does,
  an org with the fallback off waits in the rebuild, and Health names the org
  (`embedding_route_rebuild_waiting`). Serve the new model and test again, or clear the
  org's endpoint.
- Each Loom process sends the endpoint at most the calls at once the org admin sets, up to
  `LOOM_EMBEDDING_ROUTE_MAX_CONCURRENCY`, so the endpoint can get up to that many from each
  Loom process at once, that many times the number of processes in all; past what it serves
  it answers 429, or 503 with `Retry-After`, which Loom treats as back-pressure. A process
  gives the calls of every org's endpoint at most `LOOM_EMBEDDING_ROUTE_REPLY_BUFFER_MB` of
  reply buffers, about 3.2 MB a call.

## Budgets and metering

- The usage meter reports an org endpoint's tokens under the deployment model's name with
  the `org-endpoint:` mark, at no cost, apart from the deployment's own spend.
- The content drain's per-org daily token budget (`daily_tokens` of
  `/v1/admin/content_embedding.set`, [one org's content
  embedding](cell-administration.md#set-one-orgs-content-embedding)) counts an org
  endpoint's tokens like any other: it bounds how much content is embedded, wherever the
  calls run.

## Related

- [Embedding routes](../architecture/embedding-routes.md)
- [Configure models and API keys](../getting-started/models-and-keys.md)
- [Security](../architecture/security.md)
