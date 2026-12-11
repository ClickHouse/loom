# Loom .NET client

A minimal client for Loom's memory ops: `memory.set`, `memory.get`, `memory.search` and
`memory.delete`. It is the first step towards a full .NET SDK; the Python and TypeScript SDKs
cover every op.

The client holds no knowledge operation and sends no session protection declaration. A
deployment with mirrored sources on refuses its session-content calls (`memory.set` and
`memory.search`) with 409 `SESSION_PROTECTION_REQUIRED`.

Requires .NET 8. Dependencies: `HttpClient` and `System.Text.Json`, both part of .NET.

## Example

Against a single-user install on this machine (`http://localhost:7777`, `dev/local`, no token):

```csharp
using ClickHouse.Loom;

using var loom = new LoomClient(new LoomClientOptions { BaseUrl = "http://localhost:7777", Org = "dev", Namespace = "local", Agent = "dotnet-demo" });
await loom.SetAsync("seat_pref", "Prefers an aisle seat on long flights.");
Console.WriteLine((await loom.GetAsync("seat_pref")).Value);
foreach (var hit in (await loom.SearchAsync("which seat should I book?", 5)).Hits) Console.WriteLine(hit.MemoryKey);
await loom.DeleteAsync("seat_pref");
```

For a team server, set `Token` and your org and namespace, or call
`LoomClient.FromEnvironment(org, ns, agent)` to read `LOOM_BASE_URL` and `LOOM_API_KEY`. A
`BaseUrl` or `Token` left unset falls back to its variable.

A key that holds nothing is not an error: `GetAsync` returns a result whose `Found` is false.

`GetAsync(key, knownAsOf, asOf)` reads what the key held at another time: `knownAsOf` is
the record time, `asOf` the date in the world, and either may be null. The answer's `Raw`
carries the `verdict` and the `coverage` block
([past-time reads](../../docs/features/memory/past-time-reads.md)). An answer without the
block throws `LoomException` with code `PAST_TIME_NOT_ANSWERED`: the server that answered
did not read the time field and served today's state, as an older build does during a
rolling upgrade.

`CallAsync(op, input)` reaches any op by name, for the ops this client has no typed
method for: `input` is a dictionary of the op's input fields and the answer is its JSON
object.

Each method takes an optional dictionary of the op's other input fields (`tags`, `memory_type`,
`user_id`, `session_id`, …), named as
[the operations reference](../../docs/reference/operations/memory.md) names them, and a
`CancellationToken`. Each result keeps the whole response as `Raw`.

## Runs

`loom.WithRun(runId)` returns a client that sends the `X-Loom-Run-Id` header on every call it
makes, so Loom lists what the run read. The header adds nothing to a call's body and filters no
read. The returned client shares the original's `HttpClient` and settings and does not own the
`HttpClient`: disposing it closes nothing, and it sends until that `HttpClient` is disposed. The
original stays unlabelled.

The client has no run methods: the application opens the run with `POST /v1/run.begin`, which
answers the `run_id`, and closes it with `POST /v1/run.complete`
([run operations](../../docs/reference/operations/run.md)).

```csharp
using System.Net.Http.Json;
using System.Text.Json;

using var http = new HttpClient { BaseAddress = new Uri("http://localhost:7777") };
var begun = await http.PostAsJsonAsync("/v1/run.begin", new { org = "dev", @namespace = "local", agent = "dotnet-demo", goal = "book a flight" });
var runId = (await begun.Content.ReadFromJsonAsync<JsonElement>()).GetProperty("run_id").GetString();

using var labelled = loom.WithRun(runId);
await labelled.SearchAsync("which seat should I book?", 5); // listed under the run

await http.PostAsJsonAsync("/v1/run.complete", new { org = "dev", @namespace = "local", run_id = runId, status = "completed" });
```

The id is trimmed with `Trim()`. An id that is then empty, or that holds a character outside
printable ASCII, sends no header: the calls run unlabelled, and none fails because of the label.

## Errors

A non-2xx answer throws `LoomException`. Match on `Code` (`NOT_FOUND`, `RATE_LIMITED`, …), not
on the message. `Category` says whose move it is (`input`, `auth`, `capacity`, `dependency`,
`configuration`, `internal`) and `Retryable` whether resending can succeed later, after
`RetryAfterSeconds` when set. When the body names neither, both follow the HTTP status, as
[the errors reference](../../docs/reference/errors.md) describes. A call that got no answer has
`Status` 0 and is a retryable `dependency` error: code `UNREACHABLE` when the server could not be
reached, `TIMEOUT` when the call ran past `Timeout` (30 s by default). Cancelling through your own
`CancellationToken` throws `OperationCanceledException`, as elsewhere in .NET.

```csharp
try
{
    await loom.GetAsync("seat_pref");
}
catch (LoomException e) when (e.Code == "RATE_LIMITED")
{
    // wait e.RetryAfterSeconds
}
```

## Redirects

The `HttpClient` the client creates does not follow redirects: a 3xx answer throws a
`LoomException`, so a memory write is never sent on to another address. An `HttpClient` you pass
to the constructor keeps its own settings. .NET's default handler follows a 307 or 308 and sends
the body again; set `AllowAutoRedirect = false` on its handler for the same behavior.

## Tests

The tests use a stubbed `HttpMessageHandler` and local sockets; they need no running Loom.

```bash
cd sdk/dotnet
dotnet test
```
