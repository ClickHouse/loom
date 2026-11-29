# clickhouse-loom

Use [ClickHouse Loom](https://loom.clickhouse.com/docs/) from Rust. Loom is a
self-hosted server for shared long-term AI agent memory, document search and
code indexing.

This crate connects to a separately deployed Loom server backed by ClickHouse.
The server image is `ghcr.io/clickhouse/loom`. Use a local single-user installation
or connect to a team deployment managed by your operator.

`Client` provides typed calls for every operation in the server registry.
Calls are async and use the application's Tokio runtime. The optional `blocking`
feature provides the same operations through a synchronous client.

## Install

From your application's directory, install from crates.io:

```bash
cargo add clickhouse-loom
```

Cargo records the selected version in your application's `Cargo.toml` and
resolves its dependencies automatically.

To install from source, clone this repository and add the SDK by path:

```bash
cargo add clickhouse-loom --path ../loom/sdk/rust
```

The equivalent `Cargo.toml` dependency is:

```toml
[dependencies]
clickhouse-loom = { path = "../loom/sdk/rust" }
```

Adjust the path to your checkout.

Use the current stable Rust and Cargo toolchain for installation from crates.io.
The SDK source supports Rust 1.84+, but resolved dependencies may require a newer
toolchain.

`cargo install` installs executables. This SDK is a library added to your
application's dependencies. The crate name is `clickhouse-loom`; Rust imports it
as `clickhouse_loom`.

The repository build uses reqwest with Rustls and HTTP/2. It also depends on
serde, serde_json, Tokio, rand, uuid, httpdate, log, derive_more and base64.

## Use

The example uses `#[tokio::main]`. If your application does not already enable
Tokio's `macros` and `rt-multi-thread` features, add this dependency to its
`Cargo.toml`:

```toml
[dependencies]
tokio = { version = "1", features = ["macros", "rt-multi-thread"] }
```

For a local [single-user installation](https://github.com/ClickHouse/loom/blob/main/docs/getting-started/quickstart.md),
connect to `http://localhost:7777` with org `dev`, namespace `local` and no token:

```rust
use clickhouse_loom::{Client, SearchRequest, SetRequest};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let bot = Client::builder("dev", "local", "my-agent")
        .base_url("http://localhost:7777")
        .api_key("")
        .build()?;
    let mut write = SetRequest::new("deploy_window", "Deploy Tue/Thu, never Friday");
    write.memory_type = Some("semantic".into());
    write.tags = Some(vec!["deployment".into()]);
    bot.set(write).await?;
    let memory = bot.get("deploy_window").await?;
    let mut search = SearchRequest::new("when do we deploy");
    search.top_k = Some(5);
    let hits = bot.search(search).await?;
    if memory.found {
        println!("{}", memory.value);
    } else {
        println!("not found");
    }
    println!("{:?}", hits.results.iter().map(|hit| &hit.memory_key).collect::<Vec<_>>());
    bot.delete("deploy_window").await?;
    Ok(())
}
```

The crates.io package includes the generated operation methods, request builders
and examples. The [Rust SDK reference](https://loom.clickhouse.com/docs/reference/rust-sdk/)
covers installation, identity, calls and errors. Run the examples from a checkout
as described in the [examples guide](examples/README.md).

For a team deployment, use your account's org and namespace with a writer token.
Set the server address through `.base_url(...)` or `LOOM_BASE_URL`, and the token
through `.api_key(...)` or `LOOM_API_KEY`. Obtain a token from **Settings → Tokens**
or ask your operator to mint one. CI and service processes can supply the address
and token through the environment.

Server setup is covered in the
[deployment guide](https://github.com/ClickHouse/loom/blob/main/docs/operations/deployment.md).

## Configuration

`Client::builder(org, namespace, agent)` accepts `base_url`, `api_key`, `timeout`,
`user_id`, `session_id`, `run_id`, `consumer`, `retry`, `pacing` and
`ratelimit_max_wait`.
The default timeout is 60 seconds per attempt. It covers the whole HTTP request
and response body. The server address comes from `LOOM_BASE_URL`, defaulting to
`http://localhost:7777`. The token comes from `LOOM_API_KEY`; without a token,
requests carry no Authorization header.
Explicit settings override the environment. `.api_key("")` disables authorization.
Empty environment values are treated as unset.

An empty org lets Loom resolve it from the configured plane, token, or local
installation. On a tokenless single-user server, an empty namespace lets Loom
fill the namespace for supported memory and search operations. Empty builder
values leave an org or namespace named in a request intact. Supply a namespace
when the operation requires an explicit target.

A blank agent name uses `sdk-rust:<program>`, based on the executable's name.
Explicit `"-"` and `"*"` retain their operation-specific meanings.

`.consumer(label)` names the product this process speaks for. The label is
stamped on every operation body that names none (absent, null, empty or `-`);
a body that names its own takes precedence. A consumer claim in the verified
token takes precedence on the server. An empty builder label stamps nothing.

Builder identity values apply to declared caller and authorship fields.
`knowledge_add` and `knowledge_upsert` receive agent and session identity;
`observe_record` receives user, session and run identity. `conversation_create`
and `conversation_append` receive the bound run identity. Procedure run recording
keeps explicit procedure author and session selectors. Recall filters keep
their explicit values. A bound run labels reads through `X-Loom-Run-Id`;
`run_get` and `run_complete` keep the request's target run ID.
Search defaults to `agent="*"` and omits user, session and namespace-scope filters.
The server chooses its default namespace scope.
Use `.agent_id(...)`, `.namespace_scope(...)`, `.user_id(...)` or `.session_id(...)` to
filter a search explicitly. Org and the addressed namespace remain bound to the client.

Set requests support JSON values, memory type, tags, TTL, confidence and
`if_match_sha256`. Accepted JSON values are objects, arrays, strings, numbers
and booleans. Top-level `null` is not accepted. Options are sent only when `Some`;
zero, false and empty collections remain values. Unset options use server defaults.
Search requests support top-k, tags, memory type and search mode.

## Request and response types

Public request, response and API error structs are `#[non_exhaustive]`.
Create requests with `new`, then chain the options you need:

```rust
let request = SearchRequest::new("when do we deploy")
    .top_k(10)
    .tags(["deployment"])
    .search_mode("hybrid");
let hits = bot.search(request).await?;
```

Each option method returns the request, ready to pass to `Client`. Repeating a
method replaces its value. String methods accept borrowed or owned strings;
`tags` accepts an iterator of either. Public fields remain writable, including
setting an option to `None` to omit it.

Read response fields directly, or include `..` when destructuring. `Error` is
also non-exhaustive: include a fallback arm when matching it. Match
`Error::Protocol { status, source, .. }`. Error codes and categories are strings.

Response decoding ignores unknown JSON fields. Optional fields use `Option<T>`
or documented defaults. Missing required response fields produce
`Error::Protocol`.
Rows that support field projection use optional fields throughout: omitted
fields remain `None`, and nullable fields retain omission, null and value.
Fields marked `repr=False` by the server are excluded from Rust `Debug` output.

## Generated contracts

Every registered operation has generated request and response types,
async methods and blocking methods. Method names replace dots with
underscores: `memory.pin` becomes `memory_pin`, and `task.create` becomes
`task_create`. Every method accepts its typed request and also provides a
`*_with_options` variant.

The memory facade preserves its public request and response types, and offers
key-only reads and deletes. It shares the transport with the generated methods:

| Method             | Operation          | Request                |
| ------------------ | ------------------ | ---------------------- |
| `set`              | `memory.set`       | `SetRequest`           |
| `get`              | `memory.get`       | key string             |
| `search`           | `memory.search`    | `SearchRequest`        |
| `delete`           | `memory.delete`    | key string             |
| `context_pack`     | `context.pack`     | `ContextPackInput`     |
| `knowledge_add`    | `knowledge.add`    | `KnowledgeAddInput`    |
| `knowledge_get`    | `knowledge.get`    | `KnowledgeGetInput`    |
| `knowledge_search` | `knowledge.search` | `KnowledgeSearchInput` |
| `health`           | `ops.health`       | `OpsHealthInput`       |
| `capabilities`     | `ops.capabilities` | `OpsCapabilitiesInput` |

`memory_set(MemorySetInput)`, `memory_get(MemoryGetInput)`,
`memory_search(MemorySearchInput)` and `memory_delete(MemoryDeleteInput)` expose
the full wire contracts. They return the matching `Memory*Output` types.
The facade's `set`, `get`, `search` and `delete` retain `SetResponse`,
`GetResponse`, `SearchResponse` and `DeleteResponse`.
Every generated request has `send(&client, CallOptions)` and uses the same transport.
Every method also has a `*_with_options` variant. Context and knowledge constructors
omit bound identity arguments; for example, `ContextPackInput::new().query("task")`
and `KnowledgeAddInput::new("urn:guide", "Guide text")`.

```rust
use clickhouse_loom::{CallOptions, MemoryGetInput};

# async fn example(client: clickhouse_loom::Client) -> Result<(), clickhouse_loom::CallFailure> {
let memory = MemoryGetInput::new("preference")
    .fields(["value", "tags"])
    .follow(true)
    .send(&client, CallOptions::default())
    .await?;
println!("{:?}", memory.data.found);
# Ok(())
# }
```

Nullable generated request fields use `Option<Option<T>>`. `None` omits the field,
`Some(None)` sends null and `Some(Some(value))` sends a value. Value setters keep
their plain argument types; `<field>_null()` sends null explicitly.
For example, `.ttl_seconds(60)` sends a number and `.ttl_seconds_null()` sends null.
Nonnullable options reject null during decoding.

`CollectionDeleteInput::new("target-collection")` requires the namespace to
purge. The client preserves this target regardless of its bound namespace.
`memory.list` uses bound agent, user and session values only for omitted
filters; explicit values and wildcards survive.

Projected responses preserve field presence: `MemoryGetOutput.pinned` is
`Option<bool>`. Unprojected responses follow server defaults:
`MemorySearchHit.version` and `namespace` default to zero and an empty string.
`MemorySearchOutput.embedding_model` is required; `retrieval_risk` defaults to
`"abstain"` and `term_leg` to `"off"`. Unbounded integer fields use `Integer`.

The memory facade keeps its own decoding contract: `GetResponse.pinned`,
`SearchHit.version` and `SearchHit.namespace` are optional. `SearchResponse`
does not require `embedding_model`, and missing `retrieval_risk` and `term_leg`
decode as empty strings. `SetRequest.ttl_seconds` remains `Option<i64>`;
use `MemorySetInput` to send an explicit null or other full wire fields.

Maintainers regenerate from the repository root with Python dependencies and
`rustfmt` installed:

```bash
python scripts/codegen/sdk_rust_gen.py
python scripts/codegen/sdk_rust_gen.py --check
python scripts/codegen/sdk_rust_gen.py --fixtures
python scripts/codegen/sdk_rust_gen.py --fixtures --check
```

The source SDK contains the generated Rust files and needs no Python runtime.

## Results and errors

`get` returns `GetResponse` with `found=false` for an absent memory.
`delete` returns `DeleteResponse` with `tombstoned=false` when nothing was deleted.
Deletion writes a tombstone; it is not a physical erasure.
`set` can merge with an existing memory: check `noop` and `merged_into_key`
before assuming the requested key holds a row. Versions use `u64`.

Search hits preserve source, chunk parent keys, attribution, provenance, ranking
and usage fields. Use a chunk's `parent_memory_key` to fetch or credit its parent.
Check `SearchResponse.abstain`, `abstain_code`, `retrieval_risk`, `degraded` and
`pending_extraction` before treating the hits as an answer. Pending extraction
means an empty response may precede a completed save. `reinforcement` is `None`
when recall credit was not disclosed. An omitted risk label is empty in
`SearchResponse` and defaults to `"abstain"` in the generated `MemorySearchOutput`.

`SearchHit.agent` names the row's writer. For governed definitions, inspect
`SearchHit.governed` and `SearchResponse.term_leg`; `retrieval_risk` describes the
other hits.

The typed error methods and the retry behavior below apply to the SDK installed
from this checkout. The published `0.1.1` crate exposes the raw `ApiError`
fields, including `category` and `retryable`.

```rust
use clickhouse_loom::Error;

match bot.get("deploy_window").await {
    Err(Error::Api(error)) => {
        eprintln!("{} {} {:?} {}", error.status, error.code, error.kind(), error.category());
    }
    Err(error) => eprintln!("{error}"),
    Ok(memory) => println!("found={}", memory.found),
}
```

API errors preserve the server's code, message, optional category and
retryable flag, retry hints, request ID and raw detail. Unknown error codes and
categories remain strings in those fields. An error response without a JSON
body still carries the HTTP status. `Error::Transport` reports HTTP transport
failures; `Error::Protocol` reports an invalid successful response.

`ApiError::kind` is the typed class of an API error. A known code picks it;
otherwise the HTTP status does: 400 and 422 are `Validation`, 401 and 403
`Auth`, 404 `NotFound`, and 409 and 412 `PreconditionFailed`. HTTP 429 is
always `RateLimited`. HTTP 5xx is `BackendUnavailable` unless the code is
`IDEMPOTENT_IN_PROGRESS`. If neither the code nor the status supplies a kind,
`kind()` returns `Other`; inspect `code` for more detail.

`Error::category` and `Error::retryable` give the class in effect: the category
and flag the server declared, else the SDK's own class. By status alone, 401
and 403 are `Auth`; 408 and 429 are `Capacity` and retryable; 502, 503 and 504
are `Dependency` and retryable; any other 5xx is `Internal` and any other
status `Input`, neither retryable. A code the SDK never retries, such as
`ANALYSIS_UNAVAILABLE` or `PUBLICATION_PENDING`, keeps its own category and is
never retryable. A 5xx on an operation that is not declared idempotent is not
retryable when its body names no flag, since the call may have written;
`AUTH_UNAVAILABLE` shows that nothing ran. A transport failure is
`Dependency`: retryable when the server was never reached, otherwise not, since
the call may have run. An invalid response is `Internal`.

A `PreconditionFailed` can carry the live row's hash in `current_sha256()`.
Use it to check which revision the server rejected the request against. For a definition's approval,
show the current text again and never resend the hash unseen. A `WrongCell`
answer names the `org` and the `cell` to call instead; `cell` is empty when the
server does not know it.

## Per-call options and metadata

The `*_with_options` methods take `CallOptions` and return
`Result<CallResult<T>, CallFailure>`. Methods without options return the typed
response and `Error`.

```rust
use clickhouse_loom::{CallOptions, RetryPolicy};
use std::time::Duration;

let options = CallOptions::default()
    .timeout(Duration::from_secs(5))
    .retry(RetryPolicy::disabled())
    .request_id("recall-1");
match bot.get_with_options("deploy_window", options).await {
    Ok(result) => println!("found={} rid={} attempts={}",
        result.data.found, result.metadata.request_id, result.metadata.attempts),
    Err(failure) => {
        if let Some(meta) = &failure.metadata {
            eprintln!("rid={} status={:?} attempts={}",
                meta.request_id, meta.status, meta.attempts);
        }
        eprintln!("{}", failure.error);
    }
}
```

Options override one call and leave the client's defaults intact. Timeout covers
each HTTP attempt, including its response body; it can exceed the client timeout.
Retries and 429 pacing reuse the call's request ID and write key. Disabling retries
leaves pacing enabled; configure pacing on the client.

Use `.idempotency_key("logical-write")` on a declared idempotent write to resubmit
the same operation and payload with the same key. Set, delete, knowledge add and
health generate a fresh key per logical call when none is supplied. Read-only,
nonidempotent and unknown operations reject explicit write keys.
Request IDs must contain 1–64 letters, digits, dots,
underscores or hyphens; write keys must contain visible ASCII characters.
Invalid options fail before dispatch.

`CallMetadata` contains the sent and echoed request IDs, optional HTTP status,
schema version, app duration from Server-Timing, rate-limit headers, hint headers
and the total number of HTTP attempts, including pacing rounds. It describes the
final attempt. Missing or invalid headers stay absent. Without an echoed ID,
`request_id` is the sent ID.

`CallFailure.error` preserves the original `Error` classification and source.
Its metadata is absent for validation and encoding failures. A network failure
before response headers has `status=None`; an interrupted response body retains
the received headers. The final attempt never inherits an earlier response's
metadata.

## Retries and logging

Operation policies come from the full server registry. A 429 is paced on
every operation: the server answers it before running anything. Other retries
after dispatch require declared idempotence, for HTTP status retries and
incomplete responses, unless the answer shows nothing ran. HTTP 408 and
`AUTH_UNAVAILABLE` are retried on any operation. `RetryTimeouts::Always` does
not enable nonidempotent operations.

Calls do not follow redirects. Retry and pacing defaults are:

- Up to 3 attempts on connection failures, HTTP 408 and HTTP 500–599.
  For a nonidempotent operation, only HTTP 408 and `AUTH_UNAVAILABLE`
  qualify for status retries under this budget.
  Configuration errors and the SDK's excluded error codes stop retries;
  `retryable=false` alone does not stop a status retry.
- Exponential backoff starts at 100 ms, doubles to a 5 second ceiling, and uses
  jitter in the range 0.75–1.25 times the delay. A valid `Retry-After` of up to
  60 seconds replaces backoff. Headers take precedence over `detail.retry_after_s`;
  numeric seconds and HTTP dates are accepted.
- Declared idempotent writes generate one UUID idempotency key per call and reuse it
  across retries and pacing. Timeouts and incomplete responses retry these
  writes by default. `get` and `search` do not retry those failures by default.
- Pacing is enabled separately from retries. On a 429, the client waits for the
  server's hint if it fits the remaining sleep budget (15 seconds per call by
  default). Missing or invalid hints use 1 second. A zero hint or a wait
  beyond the remaining budget returns the 429 without resending.
  Each pacing round starts a fresh retry budget. Recorded `X-RateLimit-*`
  headers can also delay a subsequent call to the same operation.

Configure retries through `RetryPolicy::default()` and its public fields:

```rust
use clickhouse_loom::{Client, RetryPolicy, RetryTimeouts};
use std::time::Duration;

let mut retry = RetryPolicy::default();
retry.max_attempts = 4;
retry.total_backoff_budget = Some(Duration::from_secs(3));
retry.retry_timeouts = RetryTimeouts::Never;
let bot = Client::builder("dev", "local", "my-agent")
    .retry(retry)
    .ratelimit_max_wait(Duration::from_secs(5))
    .build()?;

// An override clone shares connections and rate state, keeping the original policy.
let once = bot.with_retry(RetryPolicy::disabled())?;
let memory = once.get("deploy_window").await?;
```

`RetryPolicy` also exposes `backoff`, `backoff_max`, `backoff_jitter`, `statuses`,
`retry_connection_errors`, `respect_retry_after` and `max_retry_after`.
`RetryTimeouts::Always` explicitly allows read retries after incomplete responses.
Policies are validated on `build` and `with_retry`. `None` for
`total_backoff_budget` means no total backoff limit.
To disable both automatic retries and 429 waiting, use
`.retry(RetryPolicy::disabled()).pacing(false)`.

The SDK logs through the `log` facade under the `clickhouse_loom` target:
completed calls at INFO, retries and rate-limit waits at WARN, final failures at
ERROR and attempts at DEBUG. Your application's logging configuration routes
these records. Records contain the operation or route, request ID, attempts
and timing. Tokens, request bodies, server addresses and server error text are
not logged. Every operation call carries SDK identity headers, `X-Request-Id`
and a cumulative `X-Loom-Retry-Count` starting at 0.

A final transport failure may follow a committed write. An independent call
generates a different idempotency key; read the result before submitting it again.
`Client` is `Clone`, `Send` and `Sync`. Clones share the HTTP connection pool
and rate state and can make concurrent calls. When built from this repository,
the SDK negotiates HTTP/2 over ALPN for `https` connections and falls back to
HTTP/1.1. Plain `http` uses HTTP/1.1. Dropping a call future or applying an
external timeout stops requests, retry sleeps and pacing sleeps in that future.
There are no detached retry tasks. Cancellation does not roll back a write or
guarantee the server stops processing it.

## Generic calls

`Client::call<T>` accepts a dotted operation name, a serializable object and
`CallOptions`. Every registered operation has a generated response type;
generic calls also accept `serde_json::Value`:

```rust
use clickhouse_loom::CallOptions;
use serde_json::{json, Value};

let result = bot.call::<Value>(
    "memory.pin",
    &json!({"memory_key": "deploy_window", "value": "Deploy on weekdays"}),
    CallOptions::default(),
).await?;
println!("{} attempts={}", result.data, result.metadata.attempts);
```

Known operations use generated identity and retry policies.
Bound org, write scope and authorship override their declared request fields.
Namespace operations preserve explicit targets and default omitted required
namespaces to the client's namespace. Collection creation can leave its name
to the server; collection deletion requires an explicit target.
Nullable namespace filters, including cost and audit rollups, preserve explicit
values, null and omission. Memory row selectors preserve explicit agent, user,
session and run values, with client defaults for omitted personal-view fields.
Promotion and verification select the requested source identity. Conversation
update, delete, compact and unsave calls preserve explicit targets and default
omitted target fields to the client identity.
`memory.recall` and `memory.brief` default only their required agent; optional
filters use server defaults. `code.grep` omits `include_body` unless supplied,
so the server chooses its default from `mode`. Unknown operations receive
bound org and namespace only. They retry connection failures before dispatch
and an answer that shows nothing ran (HTTP 408, `AUTH_UNAVAILABLE`); a 429 is
paced. They do not retry other HTTP errors, timeouts or incomplete responses.
The server validates fields and authorizes every operation.

## Routes outside the op registry

The SDK built from this repository provides `request` and `request_json` for
routes outside the registry, such as `/v1/whoami`,
`/v1/me/service_accounts.create` and `/v1/knowledge.upload`:

```rust
use clickhouse_loom::RouteRequest;
use serde_json::{json, Value};

let me: Value = bot.request_json(RouteRequest::get("/v1/whoami")).await?;
let chosen: Value = bot
    .request_json(RouteRequest::post("/v1/me/set-default-namespace").json(&json!({"namespace": "eng"})))
    .await?;
let stored: Value = bot
    .request_json(
        RouteRequest::post("/v1/knowledge.upload")
            .query("org", "dev")
            .query("namespace", "local")
            .query("filename", "guide.pdf")
            .query("content_type", "application/pdf")
            .bytes("application/pdf", std::fs::read("guide.pdf")?),
    )
    .await?;
```

`RouteRequest::new` takes any `Method`; `get`, `post` and `delete` name the
common ones. The path starts with `/` and is resolved on the server the client
is bound to. `json` sends a serializable body and `bytes` sends raw bytes with
their media type as the `Content-Type` header; each replaces the body set
before it. The body and query go out as given: no bound identity is added, and
a route takes the org, namespace and other fields it needs from them.

`request` returns the whole response of a status below 400 with its status and
headers; a redirect is returned, not followed. `request_json` decodes the body
as the requested type; an empty body decodes as an empty object and an invalid
one is `Error::Protocol`. A status of 400 or higher is `Error::Api`. The SDK
resends only on a 429, after the server's hint and within the client's pacing
budget. The HTTP transport does not retry requests. A refused HTTP/2 stream
returns `Error::Transport`.

`request_with_options` and `request_json_with_options` accept `CallOptions`
and return `CallResult` or `CallFailure`. Only `timeout` and `request_id`
apply; a write key is refused. The blocking client provides the same four
methods without `.await`.

## Capability probe

`probe` fetches `ops.capabilities` on each call and compares the operations and
request fields your application needs:

```rust
use clickhouse_loom::{Client, ProbeRequest};

# async fn example(bot: Client) -> Result<(), clickhouse_loom::Error> {
let report = bot
    .probe(
        ProbeRequest::new()
            .ops(["memory.set", "memory.search"])
            .fields("memory.set", ["tags"]),
    )
    .await?;
println!("build={} schema={} ok={}", report.build_commit, report.schema_version, report.ok);
println!("missing operations: {:?}", report.missing_ops);
println!("missing request fields: {:?}", report.missing_fields);
println!("unknown to SDK: {:?}", report.unknown_to_sdk);
# Ok(())
# }
```

Missing capabilities return a report with `ok = false`. HTTP, transport and
response decoding failures return an error. `unknown_to_sdk` lists server
operations absent from the SDK's generated registry, sorted by name; these do
not make `ok` false. Missing operation and field lists preserve the requested
order and duplicates; the field map sorts operation names. An absent operation
makes all its requested fields missing.
An empty request returns `ok = true`.

`probe_with_options` accepts `CallOptions` and returns `CallResult<ProbeReport>`
with the capability response's metadata. The blocking client provides the same
methods without `.await`.

## What the token may call

`token_claims` decodes the bearer token's payload without verifying it.
`permissions(max_age)` returns the deployment's served
operations paired with those claims, reusing a snapshot at most `max_age` old;
a zero age fetches again. `can_call(op)` compares the declared minimum role
with the token's claimed role and write scope for the client's explicit org and
namespace. It returns `None` if the SDK cannot make that comparison. The server
checks live grants, revocation and other policies on every call.

```rust
# async fn example(bot: clickhouse_loom::Client) -> Result<(), clickhouse_loom::Error> {
let write_hint = bot.can_call("memory.set").await?;
let caps = bot.permissions(std::time::Duration::ZERO).await?;
println!("write role hint: {write_hint:?}; build: {}", caps.build_commit);
# Ok(())
# }
```

## Guide and mentor

`guide(part)` returns `mentor.guide` as Markdown for the system prompt of an
agent that has no plugin to carry it: `MentorGuideInputPart::Skill` is the loop,
where each kind of state goes and how to read answers; `Reference` is every
plane with its operations; `All` is both.

`mentor()` returns `mentor.brief` for this identity over the server's default
window: the planes it never uses, the hints with the counts behind them, and
whether past hints were followed. `mentor_with_window(seconds)` requests a
lookback window.

```rust
use clickhouse_loom::{Client, MentorGuideInputPart};

# async fn example(bot: Client) -> Result<(), clickhouse_loom::Error> {
let _skill = bot.guide(MentorGuideInputPart::All).await?;
let brief = bot.mentor_with_window(7 * 24 * 3600).await?;
println!("{} sessions, {} hints", brief.sessions, brief.hints.len());
# Ok(())
# }
```

Guide and mentor calls use a ten second timeout per attempt. They run only
when called. The blocking client provides the same methods without `.await`.

## Blocking calls

Enable the feature in the consuming application's `Cargo.toml`:

```toml
[dependencies]
clickhouse-loom = { path = "/path/to/loom/sdk/rust", features = ["blocking"] }
```

```rust
use clickhouse_loom::{blocking::Client, ProbeRequest};

let bot = Client::builder("dev", "local", "my-agent").build()?;
let report = bot.probe(ProbeRequest::new().ops(["memory.set", "memory.search"]))?;
println!("schema={} ok={}", report.schema_version, report.ok);
```

The blocking client owns a dedicated runtime thread and reuses the async
transport's wire contracts, retry rules and metadata. Clones share that thread
and connection pool and can call concurrently from separate OS threads.
The last clone joins the worker when dropped. `with_retry` changes only the
clone's policy; call-level retry options take precedence.

Construction and destruction are allowed inside Tokio, but blocking calls return
`Error::Configuration` on threads entered into a Tokio runtime, including
`spawn_blocking` closures. Use the async client there or call from a separate
OS thread. The default async feature set does not include the blocking client.

## Examples

The [examples guide](examples/README.md) covers configuration, prerequisites,
the call sequence, output and cleanup for each program:

| Example                                                           | Demonstrates                                                                             |
| ----------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| [memory.rs](examples/memory.rs)                                   | Save → read → lexical search → delete → confirm absence                                  |
| [operations.rs](examples/operations.rs)                           | Async memory, knowledge and context calls, per-call options, metadata and request `send` |
| [blocking.rs](examples/blocking.rs)                               | The memory, knowledge and context flow with the blocking client                          |
| [agent_memory.rs](examples/agent_memory.rs)                       | Travel recall and grounded answers                                                       |
| [document_search.rs](examples/document_search.rs)                 | Document citations and off-topic abstention                                              |
| [code_lookup.rs](examples/code_lookup.rs)                         | Selected code lookup with bounded evidence                                               |
| [fact_document_evidence.rs](examples/fact_document_evidence.rs)   | Identity-checked fact and document section reads                                         |
| [multi_agent_handoff.rs](examples/multi_agent_handoff.rs)         | Task leases, result receipts and writer provenance                                       |
| [support_agent_memory.rs](examples/support_agent_memory.rs)       | Customer isolation, revision and erasure                                                 |
| [software_factory_memory.rs](examples/software_factory_memory.rs) | Derived source note and review-agent source recheck                                      |

These seven scenarios correspond to the portable Python examples. The
[parity table](examples/README.md#python-scenario-parity) also documents the
Python-only Pipecat adapter and each scenario's credentials and provider needs.

Run from a Loom checkout's repository root after setting the server address,
token, org and namespace as described in the guide:

```bash
cargo run --manifest-path sdk/rust/Cargo.toml --example memory
cargo run --manifest-path sdk/rust/Cargo.toml --example operations
cargo run --manifest-path sdk/rust/Cargo.toml --features blocking --example blocking
```

## Tests

From `sdk/rust`:

```bash
cargo fmt --check
CARGO_RESOLVER_INCOMPATIBLE_RUST_VERSIONS=fallback cargo generate-lockfile
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
RUSTDOCFLAGS="-D warnings" cargo doc --locked --no-deps
cargo package --locked
cargo test --locked --features blocking
cargo clippy --locked --all-targets --features blocking -- -D warnings
RUSTDOCFLAGS="-D warnings" cargo doc --locked --no-deps --features blocking
cargo package --locked --features blocking
```

CI runs both feature configurations on Rust 1.84.1 and stable and compares the packaged license
with the repository license. Unit and HTTP fixture tests cover response compatibility
without requiring Loom or a database.
Generated contract tests decode every operation's request and response and compare
response defaults with the server schema. HTTP tests check run targets, recall
filters and write authorship in both client configurations.

The authenticated integration job runs `tests/live.rs` against a disposable
Loom tenant. It checks memory persistence through the legacy and full wire APIs,
namespace configuration, idempotency replay, and scope authorization. The test is
ignored in ordinary Cargo runs. With an isolated authenticated server and its
ClickHouse configured, run from the repository root:

```bash
.venv/bin/python -m pytest -q tests/integration/_rust_sdk_ci.py
```

The Python fixture mints the test's scoped tokens and runs the live Cargo test.

The resolver setting selects dependencies compatible with your Rust version.
A consuming application controls its own dependency lockfile.

## License

Apache-2.0. See [LICENSE](LICENSE).
