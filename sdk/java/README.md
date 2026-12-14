# Loom Java client

A minimal client for Loom's memory ops (`memory.set`, `memory.get`, `memory.search` and
`memory.delete`) and the conversation ops a chat memory needs (`conversation.append`,
`get`, `create`, `delete`, `threads` and `set_logging`). It is a step towards a full Java
SDK ([#53](https://github.com/ClickHouse/loom/issues/53)); the Python and TypeScript SDKs
cover every op.

The client holds no knowledge operation and sends no session protection declaration. A
deployment with mirrored sources on refuses its session-content calls (`memory.set`,
`memory.search` and `conversation.append`) with 409 `SESSION_PROTECTION_REQUIRED`.

Two chat memory modules build on it, each its own Maven project so the client keeps no
framework dependency:

- [`langchain4j/`](langchain4j/README.md): a LangChain4j `ChatMemoryStore`.
- [`spring-ai/`](spring-ai/README.md): a Spring AI `ChatMemoryRepository`.

Requires Java 17+. Dependencies: `java.net.http.HttpClient` and Jackson.

## Example

Against a single-user install on this machine (`http://localhost:7777`, `dev/local`,
no token):

```java
LoomClient loom = LoomClient.builder().baseUrl("http://localhost:7777")
    .org("dev").namespace("local").agent("java-demo").build();
loom.set("seat_pref", "Prefers an aisle seat on long flights.");
System.out.println(loom.get("seat_pref").value());
loom.search("which seat should I book?", 5).hits().forEach(h -> System.out.println(h.memoryKey()));
loom.delete("seat_pref");
```

For a team server, pass `.token(...)` and your org and namespace, or build with
`LoomClient.fromEnv(org, namespace, agent)` to read `LOOM_BASE_URL` and `LOOM_API_KEY`.

A key that holds nothing is not an error: `get` returns a result whose `found()` is false.

`get(key, knownAsOf, asOf)` reads what the key held at another time: `knownAsOf` is the
record time, `asOf` the date in the world, and either may be null. The answer's `raw()`
carries the `verdict` and the `coverage` block
([past-time reads](../../docs/features/memory/past-time-reads.md)). An answer without the
block throws `LoomException` with code `PAST_TIME_NOT_ANSWERED`: the server that answered
did not read the time field and served today's state, as an older build does during a
rolling upgrade.

`call(op, input)` reaches any op by name, for the ops this client has no typed method
for: `input` is a `Map` of the op's input fields and the answer is its JSON object.

Each method has an overload taking a `Map` of the op's other input fields (`tags`,
`memory_type`, `user_id`, `session_id`, …), named as the operations reference
([memory](../../docs/reference/operations/memory.md),
[conversation](../../docs/reference/operations/conversation.md)) names them. Each
result keeps the whole response as `raw()`.

## Conversations

```java
loom.conversationSetLogging(true);                  // an admin, or a writer in their own namespace
loom.conversationAppend("order-1234", "user", "Where is my order?");
ConversationGetResult t = loom.conversationGet("order-1234", 100, 0); // a page of messages
t.messages().forEach(m -> System.out.println(m.role() + ": " + m.content()));
loom.conversationDelete("order-1234");             // its writer or an admin; for good
```

An append the server did not keep (recording is off, or the turn was deleted meanwhile) is
not an error: `stored()` is false and `reason()` says why. `requireStored()` turns that into
a `LoomException` with `code()` `LOGGING_DISABLED` or `DELETED`.

`ConversationWindow` keeps a chat memory's message list in one thread for the modules
above: the log stays append-only and a window pointer in the thread's metadata says which
turns the memory holds.

## Runs

`loom.withRun(runId)` returns a client that sends the `X-Loom-Run-Id` header on every call
it makes, so Loom lists what the run read. The header adds nothing to a call's body and
filters no read. The returned client shares the original's `HttpClient` and settings; the
original stays unlabelled.

The client has no run methods: the application opens the run with `POST /v1/run.begin`,
which answers the `run_id`, and closes it with `POST /v1/run.complete`
([run operations](../../docs/reference/operations/run.md)).

```java
HttpClient http = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).build();
HttpRequest begin = HttpRequest.newBuilder(URI.create("http://localhost:7777/v1/run.begin"))
    .header("Content-Type", "application/json")
    .POST(HttpRequest.BodyPublishers.ofString(
        "{\"org\":\"dev\",\"namespace\":\"local\",\"agent\":\"java-demo\",\"goal\":\"book a flight\"}"))
    .build();
String runId = new ObjectMapper()
    .readTree(http.send(begin, HttpResponse.BodyHandlers.ofString()).body())
    .get("run_id").asText();

LoomClient labelled = loom.withRun(runId);
labelled.search("which seat should I book?", 5);   // listed under the run

HttpRequest complete = HttpRequest.newBuilder(URI.create("http://localhost:7777/v1/run.complete"))
    .header("Content-Type", "application/json")
    .POST(HttpRequest.BodyPublishers.ofString(
        "{\"org\":\"dev\",\"namespace\":\"local\",\"run_id\":\"" + runId + "\",\"status\":\"completed\"}"))
    .build();
http.send(complete, HttpResponse.BodyHandlers.ofString());
```

The id is trimmed with `String.strip()`. An id that is then empty, or that holds a character
outside printable ASCII, sends no header: the calls run unlabelled, and none fails because
of the label.

## Errors

A non-2xx answer throws `LoomException`. Match on `code()` (`NOT_FOUND`,
`RATE_LIMITED`, …), not on the message. `category()` says whose move it is (`input`,
`auth`, `capacity`, `dependency`, `configuration`, `internal`) and `retryable()` whether
resending can succeed later, after `retryAfterSeconds()` when set. When the body names
neither, both follow the HTTP status, as [the errors reference](../../docs/reference/errors.md)
describes. A call that got no answer (connection refused, timeout) has `status()` 0 and
is a retryable `dependency` error.

```java
try {
  loom.get("seat_pref");
} catch (LoomException e) {
  if (e.code().equals("RATE_LIMITED")) { /* wait e.retryAfterSeconds() */ }
}
```

## Tests

The tests run against a local fake HTTP server; they need no running Loom.

```bash
mvn -f sdk/java verify
```

`mvn -f sdk/java install` also installs a test jar holding that fake server, which the
chat memory modules' tests use.
