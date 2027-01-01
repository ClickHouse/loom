# Agent frameworks and orchestrators

The SDKs ship adapters that present Loom through a framework's own memory or retrieval
interface. An adapter needs its framework: in Python, the SDK extra its section names;
in TypeScript, the framework package, an optional peer dependency. The Python LangGraph
adapter and both Strands adapters import without their framework. Identity comes from the Loom `Agent` the adapter wraps, and isolation is
Loom's namespace authorization. Every adapter calls your Loom server through the SDK: the
data is stored in your Loom deployment (ClickHouse, and Postgres for live memory under the
[Postgres memory authority](../../architecture/storage-authority.md)), and no adapter adds
or needs another database, vector store or cache.

| Framework                      | Adapter                                                                                | SDK                                                       | Framework interface                                                      |
| ------------------------------ | -------------------------------------------------------------------------------------- | --------------------------------------------------------- | ------------------------------------------------------------------------ |
| LangChain                      | `LoomKnowledgeRetriever`, `LoomMemoryRetriever`                                        | Python, `loom.integrations.langchain`                     | `BaseRetriever`                                                          |
| LangChain.js                   | `LoomKnowledgeRetriever`, `LoomMemoryRetriever`                                        | TypeScript, `@clickhouse/loom/integrations/langchain`     | `BaseRetriever` from `@langchain/core`                                   |
| LlamaIndex                     | `LoomRetriever`, `LoomMemoryBlock`                                                     | Python, `loom.integrations.llamaindex`                    | `BaseRetriever`, `BaseMemoryBlock`                                       |
| OpenAI Agents SDK              | `loom_tools`, `LoomSession`                                                            | Python, `loom.integrations.openai_agents`                 | `FunctionTool`, the `Session` protocol                                   |
| OpenAI Agents SDK (TypeScript) | `loomTools`, `LoomSession`                                                             | TypeScript, `@clickhouse/loom/integrations/openai-agents` | `tool()` from `@openai/agents`, `Session`                                |
| CrewAI                         | `LoomCrewMemory`, `loom_tools`                                                         | Python, `loom.integrations.crewai`                        | `crewai.memory.Memory`, `crewai.tools.BaseTool`                          |
| AutoGen                        | `LoomMemory`                                                                           | Python, `loom.integrations.autogen`                       | `autogen_core.memory.Memory`                                             |
| AG2                            | `LoomRecallPolicy`, `loom_tools`                                                       | Python, `loom.integrations.ag2`                           | `ag2.assembly.AssemblyPolicy`, `tool()` from `ag2.tools`                 |
| Claude API memory tool         | `LoomMemoryTool`, `AsyncLoomMemoryTool`                                                | Python, `loom.integrations.claude_memory`                 | `BetaAbstractMemoryTool`, `BetaAsyncAbstractMemoryTool` from `anthropic` |
| Claude API memory tool         | `loomMemoryTool`                                                                       | TypeScript, `@clickhouse/loom/integrations/claude-memory` | `betaMemoryTool` from `@anthropic-ai/sdk`                                |
| Microsoft Agent Framework      | `LoomContextProvider`                                                                  | Python, `loom.integrations.agent_framework`               | `agent_framework.ContextProvider`                                        |
| Google ADK                     | `LoomMemoryService`                                                                    | Python, `loom.integrations.google_adk`                    | `google.adk.memory.BaseMemoryService`                                    |
| Google ADK (TypeScript)        | `LoomMemoryService`                                                                    | TypeScript, `@clickhouse/loom/integrations/google-adk`    | `BaseMemoryService` from `@google/adk`                                   |
| Pydantic AI                    | `loom_toolset`                                                                         | Python, `loom.integrations.pydantic_ai`                   | `FunctionToolset`                                                        |
| Mastra                         | `loomTools`, `LoomMemoryStorage`                                                       | TypeScript, `@clickhouse/loom/integrations/mastra`        | `createTool`, `MemoryStorage` from `@mastra/core`                        |
| AI SDK                         | `loomTools`                                                                            | TypeScript, `@clickhouse/loom/integrations/ai-sdk`        | `tool()` from `ai`                                                       |
| n8n                            | Loom Chat Memory, Loom                                                                 | `@clickhouse/n8n-nodes-loom`                              | AI Memory sub-node and action/tool node                                  |
| LangGraph                      | `LoomStore`                                                                            | Python, `loom.integrations.langgraph`                     | `BaseStore`                                                              |
| LangGraph.js                   | `LoomStore`                                                                            | TypeScript, `@clickhouse/loom/integrations/langgraph`     | `BaseStore` from `@langchain/langgraph-checkpoint`                       |
| Strands Agents                 | `LoomMemoryStore`                                                                      | Python, `loom.integrations.strands`                       | the `MemoryStore` protocol                                               |
| Strands Agents                 | `LoomMemoryStore`                                                                      | TypeScript, `@clickhouse/loom/integrations/strands`       | the same protocol, structurally                                          |
| Pipecat                        | `LoomMemoryService`                                                                    | Python, `loom.integrations.pipecat`                       | recall and capture `FrameProcessor`s                                     |
| Dify                           | Remember, Recall, Search knowledge                                                     | `integrations/dify` standalone plugin                     | Native Dify tools                                                        |
| Haystack                       | `LoomDocumentStore`, `LoomRetriever`                                                   | Python, `loom.integrations.haystack`                      | `DocumentStore` protocol, retrieval component                            |
| Agno                           | `LoomMemoryDb`                                                                         | Python, `loom.integrations.agno`                          | `BaseDb` user-memory methods                                             |
| Langflow                       | Loom                                                                                   | `integrations/langflow` custom component                  | Langflow `Component`                                                     |
| DSPy                           | `LoomKnowledgeRetriever`, `LoomMemoryRetriever`, `LoomCodeRetriever`, `LoomSaveLesson` | Python, `loom.integrations.dspy`                          | a retriever callable returning `dspy.Prediction`, `dspy.Tool`            |
| Semantic Kernel                | `loom_plugin`                                                                          | Python, `loom.integrations.semantic_kernel`               | `KernelPlugin` of `kernel_function` tools                                |

A bot's write that declares nothing after its run read nothing in Loom is refused 422
`derivation_required` ([labels](../../architecture/labels.md#writer-rules)). An adapter
cannot tell where the framework's text came from, but a run that read nothing in Loom took
none of it from Loom, so the adapters that write `memory.set` (CrewAI's `remember`,
AutoGen's `add`, Google ADK's `add_memory`, Agno's `LoomMemoryDb`, LangGraph's `put`,
Strands' `add` and DSPy's `LoomSaveLesson`, in Python; LangGraph.js's `put`, Mastra's
`LoomMemoryStorage` and Strands' `add`, in TypeScript) send such a refused write once more
with `labels: []`. A refusal that names a namespace the run read, or the target's
`label_person_writes` setting, raises.

Attribution follows the run, the session and the token: a write carries the per-item items
that its run, its MCP session's run and its token or sign-in session read, the last within
[`LOOM_LABELS_TOKEN_RUN_WINDOW_S`](../../reference/configuration.md)
([per-item reads and attribution](../../architecture/labels.md#per-item-reads-and-attribution)).
So when a client reads through its agent's token and saves through another, its saves
that share no run or agent session with those reads fall outside the technical guarantee:
Loom cannot tie them to those reads, and they carry none of the items the agent read
([what per-item protection covers](../../architecture/security.md#what-per-item-protection-covers)).
A client that saves through its agent's own token keeps those saves attributed within that
window, or within a run or MCP session they share.

Any other framework that can call an HTTP endpoint or an MCP server uses Loom directly:
see [agent integration](../../guides/agent-integration.md) and
[MCP clients](./mcp-clients.md).

## A server toolset as the model's tools

`agent.tools(toolset=...)` in Python and `agent.tools(scope, { toolset })` in TypeScript
build the model's tools from the server's MCP listing on that toolset, such as `context`
or `core+context`. The names, descriptions and input schemas are the listing's, each call
runs as an MCP `tools/call` on one connection, and the result is the text an MCP client of
the same connection reads. A framework adapter takes the loaded helper in place of Loom's
verbs: `tools=` for the Python `loom_tools` and `loom_toolset`, and `tools` in the options
of the TypeScript `loomTools`. The helper carries its own scope and limits, so a scope,
`only` or `max_result_chars` beside it raises, as do `maxResultChars` and `codeNamespace`
in TypeScript.

```python
from loom import Agent
from loom.integrations.openai_agents import loom_tools

async with Agent(org="acme", namespace="support", agent="helpdesk") as bot:
    async with bot.tools(toolset="context", user_id="alice", reply_chars=20_000) as tools:
        function_tools = loom_tools(bot, tools=tools)
        system_prompt = tools.instructions  # then the app's own instructions
        ...
```

```ts
import { loomTools } from "@clickhouse/loom/integrations/ai-sdk";

const tools = await bot
  .tools({ userId: "alice" }, { toolset: "context", replyChars: 20_000 })
  .load();
const toolSet = loomTools(bot, {}, { tools });
const system = tools.instructions; // then the app's own instructions
// ... run the model ...
await tools.close();
```

- `load()` opens the MCP session and reads the listing once; `async with` in Python calls
  it, and `close()` ends the session. A failure to end it is logged, not raised, since the
  server ends an idle session itself. A `load()` that fails, or in Python is cancelled,
  ends the session it opened.
  `definitions()` before `load()` raises.
- `instructions` is the text the server's `initialize` answered with: how to use the
  toolset's tools and, for a caller with a token, the caller's authored profile. It holds
  none of the memories served at session start, which the server adds for other MCP
  clients: the helper reads memory through its own calls, which carry the Agent's
  audience. An MCP client's host gives it to its model, and the server records the
  handshake as a read of the profile, so put it in the model's system prompt. For an Agent
  with an audience it raises `LoomError`: the profile is the caller's own, which no
  audience narrows.
- The connection runs as the Agent. The Agent's name is the MCP client name, which the
  server takes as the connection's agent for its writes and ledger rows, lower-cased with
  each run of other characters made one hyphen, and `codex-mcp-client` taken as `codex`.
  An Agent named otherwise, such as an unnamed Agent's `sdk-python:<script>`, writes over
  MCP under another agent id than over HTTP, so the helper logs a warning naming both:
  name the Agent in lower-case letters, digits and hyphens, other than
  `codex-mcp-client`, to keep one id. By default a call's result text comes whole,
  also under an agent id such as `codex` whose MCP client the server answers with a
  pointer to `structuredContent` in place of the text. The Agent's namespace and the
  scope's user and session go into each call's arguments that leave them out. The
  namespace does not go into a code or tracker op, which names its own, nor into a
  search, which reads the caller's home and own namespaces, nor into an op newer than the
  SDK, which the server may fill none into. `execute()` also takes the
  model turn's `prompt_id` and the tool call's `tool_call_id` (`promptId`, `toolCallId`)
  for the call's ledger row.
- When only file names matter, use `bodies="paths"` on `code.search` and pass
  `compact_paths` in Python or `compactPaths` in TypeScript to `execute()`.
  For a low-risk shortlist from a fresh index, the SDK first gives this callback
  the full reply text including the trace and revision. The model then receives
  one path per line and any note about more hits. Treat paths as data.
  Store receipts within the same access scope as the search. For example,
  `await tools.execute(name, args, compact_paths=receipts.append)` saves the
  text in a per-call list in Python. In TypeScript use
  `await tools.execute(name, args, { compactPaths: text => { receipts.push(text) } })`.
  The SDK waits for an async callback. If it fails, the call raises without a retry.
  Warnings, stale results, abstentions, explanations, names requiring escaping
  and unfamiliar fields keep the original text and skip the callback.
- The scope's run goes as `X-Loom-Run-Id`; in Python so does the enclosing `run_scope`'s
  or the Agent's automatic run. When it is an active run of the caller in the token's
  default namespace, the server files each call that names no run, or names that one,
  under it, its ledger rows and receipts among them, and a write takes it in place of the
  MCP session's run, as the same call over HTTP would, and the session's run does not
  begin. Otherwise the call is filed under the session's own run, as for any MCP client.
  An Agent whose namespace is not the token's default begins its runs there (in Python
  its `run_scope`'s and automatic runs), so its MCP calls are filed under the session's
  run, where its HTTP calls are filed under its run. A write that names no run carries the
  scope's run in its arguments, as over HTTP; in Python, else the enclosing `run_scope`'s
  or the automatic run.
- A refusal returns its text, which tells the model what to change. With `raise_errors`
  (`raiseErrors`) it raises the refusal's typed error instead. An answer that left out a
  field the call sent raises `NotAppliedError` in both modes.
- The Agent's [audience](../../guides/audience-scoped-retrieval.md) goes into the
  `audience` argument of each call, since MCP refuses the `X-Loom-Audience` header; a call
  of an op that answers no content gets none. A call that names another audience raises,
  and a content answer that does not echo the audience raises `NotAppliedError` in both
  modes. With an audience, a call that runs no op the SDK knows raises `LoomError`
  before it is sent: `loom_activate`, whose primer holds the caller's own profile, as the
  server refuses that tool to a token bound to an audience, and an op newer than the SDK,
  by its own tool or through `loom_op`, since the SDK has no check that its answer kept
  to the audience. A `loom_op` help call still goes.
- `reply_chars` (`replyChars`) is the connection's reply budget in characters, from 1 to
  1,000,000. Set it at or below the cap your framework applies to a tool result: the
  server then cuts a long reply itself and names the call that reads the rest, where the
  framework would cut the text blind. The helper returns the text whole.
- An agent that writes memory takes `core+context`, never the memory verbs of
  `agent.tools()` beside `context`: one listing gives the model one set of names,
  descriptions and reply budget.
- `listing_sha256()` (`listingSha256()`) is the SHA-256 of the listing as the model reads
  it, equal to the server's hash of the same listing.
- A server of an earlier release answers `initialize` without naming the toolset it
  serves, so `load()` raises `NotAppliedError` for `toolset`. Use the helper once every
  replica runs this release.

## What `loom_recall` returns

The SDKs' `loom_recall` tool runs `memory.search` and gives the model its hits in
`memories`, in the search's order, each with its text, `similarity`, provenance and state.
These fields say how far a memory holds, each present only when set:

| Field                  | What it says                                                                                                                                                                                |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `code_changed_since`   | The commit since which the code the memory is linked to is changed or gone; `code_state` says which                                                                                         |
| `upstream_changed`     | A memory it rests on changed after it was written or last confirmed                                                                                                                         |
| `names_replaced`       | It names what a decision was about, and that decision was replaced or set aside: the newest one                                                                                             |
| `contradicted_by_user` | The day a person said it is wrong                                                                                                                                                           |
| `protected`            | Only a person may change it ([protected memories](../memory/conflicts-and-refusal.md#protected-memories))                                                                                   |
| `fact_scope_label`     | It applies in one session or branch, or to one person ([scopes](../memory/search-and-ask.md#memories-kept-for-one-session-branch-or-person)); on a private note the label ends in `private` |
| `fact_branch`          | The branch it is kept for                                                                                                                                                                   |
| `fact_scope_ended`     | That session ended or that branch merged                                                                                                                                                    |
| `private`              | It is the caller's own [private note](../namespaces-and-sharing.md#private-notes), which the model is told not to copy into a team note                                                     |

Up to three of the caller's private notes come in addition to `top_k`, placed among the
other memories by `similarity`, after a team memory of equal similarity and after a
governed definition. They count toward `max_result_chars`, and `omitted` counts those left
out. `abstain` judges the team's memories alone, so a private note can come with
`abstain: true`. When nothing was found, `searched` says where the search looked.

## Per-item content in automatic reads

A per-item document is one Loom serves through its own access list, as each copy of a
mirrored source ([which reads serve per-item
content](../../architecture/access-lists.md#which-reads-serve-per-item-content)). The
recall callbacks and knowledge readers of the adapters in the table below read on the
application's behalf, not at a model's or a person's choice, so they read through
`Agent.automatic_read` (`agent.automaticRead` in TypeScript): each read sends
`include_per_item` set to the client's `automatic_per_item` and the header
`X-Loom-Read: automatic`, with the body the SDK's own search method would send. The
framework stores, sessions and chat memories read their own rows the same way
([below](#stores-sessions-and-chat-memories)).

| `automatic_per_item` | What a knowledge reader serves                                                                                                                                                                |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `"own"` (default)    | no per-item document                                                                                                                                                                          |
| `False`              | no per-item document                                                                                                                                                                          |
| `True`               | every per-item document the caller's per-item check admits, within the collection's `recall_per_item` limit ([per-item limits](../namespaces-and-sharing.md#per-item-limits-of-a-collection)) |

The memory recalls send the same value and mark. A memory row drawn from per-item
documents, one Loom kept for a person or labelled for the readers of its documents, is
served as the table below says; a row that holds no per-item content comes back at every
setting.

| `automatic_per_item` | What a memory recall serves of the rows drawn from per-item documents                                                                    |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `"own"` (default)    | the ones the caller wrote (its `actor`) whose documents the caller's per-item check admits                                               |
| `False`              | none                                                                                                                                     |
| `True`               | every one the caller's per-item check admits, within each collection's `recall_per_item` limit; the caller's own ones past the limit too |

A personal agent's token writes and reads as its own writer, not as its person: at
`"own"` its recall serves the rows the agent wrote, and not those its person wrote from
another client. A search the application sends itself (`agent.memory.search`) is no
automatic read: it serves every such row the caller's check admits, and takes no
collection limit.

Set it where the client is built: `Agent(..., automatic_per_item=True)` (also
`SyncAgent`, `Datapack` and `Transport`), `new LoomClient({ automaticPerItem: true })` or
an `Agent`'s options in TypeScript, and `LoomClient.builder().automaticPerItem(...)` in
Java. Haystack's `LoomDocumentStore` builds its own clients, so it takes
`automatic_per_item` itself and keeps it in `to_dict`; it governs the store's list of its
documents and the search of its `LoomRetriever`.

| Adapter                           | Reads it makes on its own                                                                                                                         |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| LangChain and LangChain.js        | `LoomKnowledgeRetriever` (`knowledge.search`), `LoomMemoryRetriever` (`memory.search`)                                                            |
| LlamaIndex                        | `LoomRetriever` (`knowledge.search`), `LoomMemoryBlock` (`memory.search`)                                                                         |
| Haystack                          | `LoomRetriever` (`knowledge.search`)                                                                                                              |
| DSPy                              | `LoomKnowledgeRetriever` (`knowledge.search`), `LoomMemoryRetriever` (`memory.search`), `LoomCodeRetriever` (`code.search`)                       |
| CrewAI                            | `LoomCrewMemory.recall` (`memory.search`), `LoomSearchDocumentsTool` (`knowledge.search`)                                                         |
| AutoGen                           | `LoomMemory.update_context` (`memory.search`); a direct `query` is a deliberate read unless its caller owns automatic work (`family.automatic()`) |
| AG2                               | `LoomRecallPolicy` (`memory.search`)                                                                                                              |
| Microsoft Agent Framework         | `LoomContextProvider` before each run (`memory.search`)                                                                                           |
| Google ADK, Python and TypeScript | `LoomMemoryService.search_memory` (`searchMemory` in TypeScript; `memory.search`, then `knowledge.search`)                                        |
| Pipecat                           | the recall processor (`memory.search`)                                                                                                            |

A retriever handed to the model as a tool, such as through LangChain's
`create_retriever_tool`, DSPy's `as_tool()`, or CrewAI's `loom_search_documents`, keeps
the mark: it still reads as the client's setting says. A model's own tool calls
(`loom_recall` and the other [toolset tools](#a-server-toolset-as-the-models-tools), and
CrewAI's `loom_search_code` and `loom_save_memory`) are deliberate reads and send no
mark.

When a knowledge reader's answer, or `LoomCodeRetriever`'s, left out per-item documents the caller may read
(`applied`'s `include_per_item` entry counts them), the reader warns once per process
for each reader class, naming the count and `automatic_per_item`. Python issues a
`loom.LoomPerItemWarning`, a `UserWarning` that names the reader's own line in the SDK:
a framework calls the reader from no fixed depth below your code, so filter it by
category (`warnings.filterwarnings("ignore", category=loom.LoomPerItemWarning)`).
TypeScript emits a process warning of type `LoomPerItemWarning`, or logs one where there
is no `process`. A caller whose access admits none of the documents left out is counted
0 and not warned.

### Stores, sessions and chat memories

A framework store, session or chat memory reads back the rows it saved. Its reads of
them are automatic reads as well: each sends `include_per_item` set to the client's
`automatic_per_item` and the header `X-Loom-Read: automatic`. A row that holds no
per-item content comes back at every setting. A row that does, one Loom kept for a
person or labelled for the readers of its documents ([which reads serve per-item
content](../../architecture/access-lists.md#which-reads-serve-per-item-content)), comes
back at `True` when the token's per-item check admits each of its documents, within
each collection's limit. At `"own"` a memory row comes back when the token's writer
saved it and the check admits each of its documents, and every other such row is left
out, as is a transcript turn that carries per-item content, which comes back only at
`True`; at `False` the reads leave out every such row, the ones the token saved
included. The reads behind a store's clear, pop and update take the setting too, but for
Haystack's (below), so at `"own"` they reach only the token's own such rows and at
`False` none: a cleared session keeps the rest, and they come back at `True`. A store's
delete of one key sends `memory.delete` with no read first (the LangGraph stores'
`delete`, Agno's `delete_user_memory`), which removes the token's kept row of the key at
every setting (below). At `False`, and at `"own"` for a memory another writer saved,
Agno's upsert of a kept memory's id writes it as asked with a new `created_at`.
Haystack's `LoomDocumentStore` lists its documents (`knowledge.list`) with the setting,
then gets each one by its URI (`knowledge.get`) unmarked and with no `include_per_item`,
as it does before a write or a delete: the SDK raises when a server a release behind
leaves that field of a `knowledge.get` unapplied. That get serves every document the
token's per-item check admits at every setting, its kept documents among them, so
`FAIL`, `SKIP` and the default `NONE` never write over a kept document and
`delete_documents` finds one.

| Adapter                              | Reads of its own rows                                                                |
| ------------------------------------ | ------------------------------------------------------------------------------------ |
| LangGraph and LangGraph.js           | `LoomStore` (`memory.get`, `memory.list`, `memory.bulk_get`, `memory.search`)        |
| OpenAI Agents, Python and TypeScript | `LoomSession` (`memory.list`, `memory.get`)                                          |
| Strands, Python and TypeScript       | `LoomMemoryStore.search` (`memory.search`)                                           |
| Agno                                 | `LoomMemoryDb` (`memory.list`, `memory.get`)                                         |
| Haystack                             | `LoomDocumentStore` (`knowledge.list`)                                               |
| Mastra                               | `LoomMemoryStorage` (`memory.list`, `memory.get`)                                    |
| `Session`, Python and TypeScript     | `resume()` (`context.pack`, `conversation.get`) and `history()` (`conversation.get`) |
| Spring AI and LangChain4j            | the chat memory's conversation window (`conversation.get`, `conversation.threads`)   |
| n8n                                  | Loom Chat Memory (`memory.list`, `memory.get`), as its Per-Item Content option says  |

A save that drew on per-item content can be kept in another namespace, or under another
user, than the store reads; the write's answer then names where in its
`withheld.kept_in`. A new row Loom keeps for a person is stored under that person's
`user_id`, so an erasure of that user reaches it. An automatic `memory.get`,
`memory.list` or `memory.bulk_get` at `"own"` or `True` by a token that reads as a
person also reads the rows that token kept for the person in the namespace, whatever
user it names. A key held both by the user it names and in a row kept for the person
answers once, with the named user's row: `memory.get` serves that row whenever it finds
one, and `memory.list` lists and counts the key once. A `memory.delete` of the key by
that token, automatic or not, removes the token's kept row of the key under the same
agent and session as well as the named user's row. So the LangGraph stores, which read
under no user (`-`), the OpenAI Agents sessions, Agno and n8n read such a row back at
`"own"` and `True`. A delete of one key with no read first (the LangGraph stores'
`delete`, Agno's `delete_user_memory`) removes it at every setting. The OpenAI Agents
sessions' pop and clear, Agno's clear and the n8n chat memory's clear delete only the
rows their reads serve, so they remove it at `"own"` and `True`, not at `False`. At
`"own"` and `True` these stores' kept warnings compare the namespace alone. Those reads
need a server of the SDK's release or later: an older server reads a kept row only under
the person's user, and against it these stores at `"own"` or `True` neither read such a
save back nor warn of it. The stores of an earlier release, which send neither the mark
nor the setting, read such a row back the same way from a server of the SDK's release. A
reader that recalls under one user reads back at `"own"` and `True` only the rows kept
under that user: the TypeScript Strands store searches under its scope's `userId` when
it names one, `Session`'s `resume()` packs a flush's memories under the session's user
when it names one, and Mastra reads only the rows of its resource's user, so it reads
back a save kept for the person when its `resourceId` is the person's user. The Python
Strands store compares the namespace alone. A kept row carries the items it was drawn
from, so no read at `False` serves it, under any user, and every store and session but
Haystack warns at `False` of each save Loom kept. Haystack reads a document back by its
URI, which serves its kept documents at every setting, so it compares the namespace
alone. A store warns of a save kept in another namespace, or under another user than it
compares, naming how many rows were kept, each namespace and user they were kept under,
and the ways forward the answer offers. Python issues `loom.LoomKeptWriteWarning`, a
`UserWarning` that names the first line outside the SDK that led to the save: yours, or
the framework's where the framework calls the store. A `SyncAgent` call runs on the
agent's own thread, so the thread that made the call raises the warning once it returns.
The default `warnings` filter shows it once for each message and line. TypeScript emits
a process warning of type `LoomKeptWriteWarning` at each such save, or logs one where
there is no `process`. The n8n node writes it to the execution's memory log and the n8n
log. At `"own"` and `True` a row kept where the store reads is not warned of: the store
reads it back, as above. A session's transcript turns and the Java conversation window's
turns (`conversation.append`) are stored in their thread, where `history()` and the
window read them, so they warn of nothing.

Once an answer carries `mirrored`, which Loom sets on the answer of a request that read
a mirror (documents served through their own access lists), a session's later automatic
reads and writes stop with `AutomaticCaptureSuppressed`
([session protection](../../reference/python-sdk.md#session-protection)). A store's
read at `True`, and Haystack's get of a document by its URI at every setting, checks a
row's per-item entries against the mirrors that hold its documents, so its answer can
carry `mirrored`. At `"own"` a read checks those documents only to serve the rows the
token wrote, and at `False` its answer serves none of those rows, though a `memory.list`
that counts what it leaves out checks them at either setting: none of those checks sets
the mark. At `True` a `memory.get`, `memory.list` or `memory.bulk_get` that serves a row
another principal kept or labelled from such documents marks its answer as well; at
`"own"` and `False` a store's reads serve no such row. A save or a delete sends no
setting, and checks the per-item entries of the namespace's rows against those mirrors as
a read at `True` does; a save that drew on per-item content checks the documents it drew
on too. So in a namespace that holds a row with per-item entries, and for a save that drew
on per-item content, the answer can carry `mirrored` at every setting, and a marked save
or delete stops the session's later automatic reads and writes as a marked read does. The
n8n Loom Chat Memory keeps the same state for each conversation, in the workflow's static
data: once an answer to it, or to a Loom node that names the same Session ID and User ID,
carries `mirrored`, it neither reads nor saves any more turns of that conversation, and
loads an empty history in their place. It records a protected conversation's use (a
refused read or turn, or such an answer) at most once a day and forgets the conversation
30 days after the use it last recorded. n8n saves an active workflow's static data whole
when an execution that changed it ends, so of two executions that overlap, the one that
ends last decides what is kept: a conversation the other protected in the meantime saves
its turns again until an answer marks it once more.

## LangChain

`LoomKnowledgeRetriever` searches the namespace's documents (`knowledge.search`) and
`LoomMemoryRetriever` its memories (`memory.search`). Both are LangChain `BaseRetriever`s,
so they work with `invoke`, in a chain, and as an agent tool through
`create_retriever_tool`. Install with `pip install 'clickhouse-loom[langchain]'`.

Configure the [Loom SDK connection](../../reference/python-sdk.md#construction) and
replace `acme` and `support` with your organization and namespace.

```python
from langchain_core.documents import Document
from loom import Agent, SyncAgent
from loom.integrations.langchain import LoomKnowledgeRetriever, LoomMemoryRetriever

with SyncAgent(org="acme", namespace="support") as agent:
    docs = LoomKnowledgeRetriever(agent=agent, k=3).invoke("refund policy for annual plans")


async def recall_seat_preference(user_id: str) -> list[Document]:
    if not user_id or user_id in {"-", "*"} or user_id != user_id.strip():
        raise ValueError("Recall needs an authenticated user ID")

    async with Agent(org="acme", namespace="support") as agent:
        retriever = LoomMemoryRetriever(agent=agent, user_id=user_id)
        return await retriever.ainvoke("seat preference")
```

`invoke` needs a `SyncAgent`; `ainvoke` takes an `Agent` or a `SyncAgent`. Await
`recall_seat_preference` with the authenticated user's ID to search only their memories.

The Python retrievers retain their bound and ambient `SessionProtection` contributors at
construction and on each callback, including after client rebinding and across worker
threads. When the caller enters `family.automatic()`, retained protection also guards
automatic retrieval; without that context, direct retrieval and retriever tools stay
explicit and observe responses. A mirrored result marks all retained families before
documents return. A failed durable mark withholds the documents, and a marked family
blocks later automatic retrieval. Use separate retrievers for independent conversation
families.

| Retriever                | `page_content`  | `id`                                                                                | `metadata`                                                                                        |
| ------------------------ | --------------- | ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `LoomKnowledgeRetriever` | the chunk       | `<namespace>/<source_uri>#<chunk_idx>`                                              | `source_uri`, `chunk_idx`, `similarity`, `section`, `namespace`, `tags` and the stale signal      |
| `LoomMemoryRetriever`    | the memory text | none: a key is unique per agent, user and session, and a search reads every agent's | `namespace`, `memory_key`, `memory_type`, `similarity`, `source`, `valid_at` when the row has one |

The stale signal is the hit's `code_state`, `stale_note` and `use_guidance`, each only
when the hit carries it: whether the code a section describes changed since it was
written, what changed and where to fix the text
([living documents](../living-documents.md#what-a-search-hit-says)), and what to check
before relying on the chunk
([using retrieved guidance](../memory/history-and-provenance.md#using-retrieved-guidance)).
The LangChain.js, LlamaIndex and DSPy retrievers and the Python Google ADK memory service
carry it too.

| Field                                         | Retriever | Default                                   | Effect                                                                                 |
| --------------------------------------------- | --------- | ----------------------------------------- | -------------------------------------------------------------------------------------- |
| `k`                                           | both      | 4                                         | documents per query                                                                    |
| `search_tags`                                 | both      | none                                      | only rows carrying at least one of these Loom tags (`tags` is LangChain's own field)   |
| `uri_prefix`                                  | knowledge | none                                      | only documents whose `source_uri` starts with one of these                             |
| `namespace_scope`                             | knowledge | `this`                                    | `all_mine` adds the caller's other namespaces, up to the server's fan-out cap          |
| `search_kwargs`                               | knowledge | none                                      | further `KnowledgeClient.search` arguments, such as `since`, `search_mode` or `rerank` |
| `memory_type`                                 | memory    | every searchable type except `reflection` | only memories of this type                                                             |
| `user_id`, `session_id`, `run_id`, `agent_id` | memory    | none                                      | only that user's, session's, run's or agent's memories                                 |
| `honour_abstain`                              | memory    | `True`                                    | leave out memories below Loom's floor; no documents when Loom abstains                 |

A LangChain agent built with `create_agent` runs on LangGraph: pass `LoomStore` (below)
as its `store` for long-term memory.

Install the TypeScript SDK and its framework peer with
`npm install @clickhouse/loom@1.5.0 '@langchain/core@^1.0.0'`.
The TypeScript retrievers extend `BaseRetriever` from `@langchain/core`, return the same
documents and take the same options in camelCase, with the memory retriever's user,
session, run and agent in one `scope`:

```ts
import {
  LoomKnowledgeRetriever,
  LoomMemoryRetriever,
} from "@clickhouse/loom/integrations/langchain";

const docs = await new LoomKnowledgeRetriever(agent, { k: 3 }).invoke("refund policy");
const memories = await new LoomMemoryRetriever(agent, { scope: { userId: "alice" } }).invoke(
  "seat preference",
);
```

## LlamaIndex

`LoomRetriever` searches the namespace's documents (`knowledge.search`) as a LlamaIndex
`BaseRetriever`, for a query engine, a chat engine or a retriever tool. `LoomMemoryBlock`
is a long-term memory block for LlamaIndex's `Memory`. Install with
`pip install 'clickhouse-loom[llamaindex]==1.5.0'` (`llama-index-core` 0.14).

Call the block directly if your application holds the current turn and does not need
LlamaIndex to manage a short-term chat store. Pass a connected
[Loom agent](../../reference/python-sdk.md#construction), the application's
[session protection](../../reference/python-sdk.md#session-protection), and concrete user
and session IDs. This example reads earlier memories and submits a completed turn for
extraction. Both calls go to Loom; the example opens no chat database.

```python
from llama_index.core.llms import ChatMessage
from loom import Agent
from loom.integrations.llamaindex import LoomMemoryBlock
from loom.session_protection import SessionProtection


async def recall_and_record_turn(
    loom_agent: Agent,
    protection: SessionProtection,
    user_id: str,
    session_id: str,
    messages: list[ChatMessage],
) -> str:
    if any(
        not value or value in {"-", "*"} or value != value.strip()
        for value in (user_id, session_id)
    ):
        raise ValueError("Concrete user and session IDs are required")

    block = LoomMemoryBlock(agent=loom_agent, user_id=user_id)
    with protection.automatic():
        memories = await block.aget(messages)
        await block.aput(messages, session_id=session_id)
    return memories
```

For retrieval, call `await LoomRetriever(loom_agent, similarity_top_k=3).aretrieve(query)`.
`retrieve` (and a sync query engine) needs a `SyncAgent`; `aretrieve` also accepts a
`SyncAgent`. A node's text is the chunk, its id `<namespace>/<source_uri>#<chunk_idx>`,
its score the similarity, and its metadata `source_uri`, `chunk_idx`, `section` (when
the chunk has one), `namespace`, `tags` and the [stale signal](#langchain). Of these,
`source_uri`, `section`, `code_state` and `stale_note` reach the text a synthesizer sends
the model; the stale signal is not embedded. A query engine takes the retriever with
`RetrieverQueryEngine.from_args(LoomRetriever(agent), llm=...)` and the LLM you use.

| `LoomRetriever` argument | Default | Effect                                                                                 |
| ------------------------ | ------- | -------------------------------------------------------------------------------------- |
| `similarity_top_k`       | 4       | nodes per query                                                                        |
| `tags`                   | none    | only chunks carrying any of these Loom tags                                            |
| `uri_prefix`             | none    | only documents whose `source_uri` starts with one of these                             |
| `namespace_scope`        | `this`  | `all_mine` adds the caller's other namespaces, up to the server's fan-out cap          |
| `search_kwargs`          | none    | further `KnowledgeClient.search` arguments, such as `since`, `search_mode` or `rerank` |

To let LlamaIndex manage the short-term window, add the block to your native `Memory`
instance. Configure its chat store explicitly: `Memory.from_defaults()` can open a
SQLite store when no store is supplied. `Memory` keeps recent messages itself and
hands the block the ones that leave its short-term window, which by default is 70% of a
30,000-token limit; a shorter session hands it nothing. Call `await aflush(memory)`
(`flush(memory)` from sync code), both from
`loom.integrations.llamaindex`, when a session ends: like `Memory`'s own hand-over, it gives
what is still in the window to every block of that `Memory` and then archives it, so the
window starts empty. If a block fails, nothing is archived and the next flush hands the same
messages over again. The block's two calls:

- **`aput`** sends the user and assistant turns to `memory.set_from_messages` under the
  `Memory`'s session id; Loom extracts the facts worth keeping and resolves duplicates and
  conflicts with what it already holds. With `defer` (the default) the server queues the
  extraction, so a flush is one request and an extraction failure does not fail the turn.
- **`aget`** searches the block's namespace, across every agent writing to it, with the
  latest user message and returns the matching memories, one line each, which `Memory`
  places in the system message. It leaves out memories below Loom's floor, and returns
  nothing when Loom **abstains**.

| `LoomMemoryBlock` field | Default           | Effect                                                                                              |
| ----------------------- | ----------------- | --------------------------------------------------------------------------------------------------- |
| `agent`                 | required          | the `Agent` or `SyncAgent` the block reads and writes through                                       |
| `top_k`                 | 5                 | memories per read                                                                                   |
| `tags`                  | none              | stamped on extracted memories; reads keep memories carrying any of them                             |
| `user_id`               | none              | the end user the memories belong to; unset, reads every user's memories in the namespace            |
| `honour_abstain`        | `True`            | leave out memories below Loom's floor; nothing when Loom abstains                                   |
| `defer`                 | `True`            | queue the extraction on the server; `False` extracts inline whatever the operator's defer list says |
| `name`, `priority`      | `LoomMemories`, 0 | LlamaIndex's block name and truncation priority (0: never truncated)                                |

Give the block a `SyncAgent` when `Memory` is used through its sync methods (`get`, `put`)
or `flush` is called, which may run a call on another event loop than the one an `Agent`
was opened on; an `Agent` serves `aget` and `aput` on its own loop. Only messages the
block receives reach Loom; Loom does not manage LlamaIndex's chat store.

Wrap automatic callbacks in the application's `SessionProtection.automatic()` scope.
The retriever and memory block retain the families bound at construction and contributed
by earlier callbacks, including across client rebinding and sync worker threads. A
mirrored recall marks those families before returning. Later automatic calls refuse
protected work; explicit calls keep their response observers without becoming automatic.
`aflush` retains each Loom block's contributors before reading the native buffer. A
refused flush raises and leaves that window active for retry, without archiving it or
acknowledging an unsent extraction. The native framework owns its overflow archival;
`aflush` does not roll it back.

## Haystack

Needs a running Loom server whose indexing and search providers are configured.
Those providers may cost money.

`LoomDocumentStore` implements the document-store protocol, and `LoomRetriever`
is a retrieval component over Loom knowledge search. Install with
`pip install "clickhouse-loom[haystack]"`. The `haystack` extra requires
`haystack-ai>=3.5,<4`. Adapter tests install that extra's lower bound and the
newest release the range allows, so the next run installs a Haystack 3.x release
after one is published. Haystack 4 stays outside the range until the adapter has
been run against it. See
[framework adapters](../../development/testing.md#framework-adapters).

`count_documents` and `filter_documents` list every document in the store and
download each one. Retrieval asks `knowledge.search` for 100 chunks, the default
maximum (the `search_top_k_max` setting), then
returns distinct documents. Repeated chunks can leave fewer than `top_k`
documents.

```python
from haystack import Document, Pipeline
from haystack.components.writers import DocumentWriter
from loom.integrations.haystack import LoomDocumentStore, LoomRetriever

store = LoomDocumentStore("acme", "support")
DocumentWriter(store).run(
    documents=[Document(id="travel", content="Boarding starts 30 minutes before departure.")]
)
pipeline = Pipeline()
pipeline.add_component("recall", LoomRetriever(store, top_k=5))
result = pipeline.run({"recall": {"query": "When does boarding start?"}})
```

Set `LOOM_BASE_URL` and `LOOM_API_KEY` for the deployment. The token is a Haystack
`Secret` referencing the environment by default, so `to_dict` and pipeline exports
carry the variable name. A token supplied with `Secret.from_token` works at runtime
but Haystack refuses to serialize it. The store accepts `base_url=`, `api_key=`,
`agent=` (default `haystack`), `store=` (default `default`) and
[`automatic_per_item=`](#per-item-content-in-automatic-reads) (default `"own"`, kept
in `to_dict`), which applies to the store's list of its documents and the search of a
`LoomRetriever` over the store, and not to its get of a document by its URI, among them
the retriever's get of each hit. Explicit endpoint URLs cannot contain credentials, query
strings or fragments.

Each store maps a document id to a hashed URI under its own `haystack://` prefix and
marks its rows with a store tag. Native document serialization preserves ids,
metadata, embeddings and binary fields in Loom's original-file bytes; text is indexed
for search. A document without text indexes its id. Data stays in the user's Loom
deployment, with no additional database, vector store or cache. Documents are shared
by the namespace; use separate namespaces and scoped tokens for untrusted apps.

The store implements count, full-document filtering, writes with Haystack duplicate
policies and deletion. `DuplicatePolicy.NONE` has the same behavior as `FAIL`.
Filters use Haystack's native nested comparison and logic predicates over the full
stored documents. Counting and filtering list and hydrate the store, so large stores
incur a full read. Missing ids raise `MissingDocumentError`; writes and batched
deletions can partially finish when a request fails. Concurrent writes can return a
conflict from Loom; duplicate checks are not a transaction across writers.

The retriever accepts `top_k` from 1 to 100 and `search_mode` of `hybrid` (default),
`semantic` or `lexical`. It searches only this store in this namespace. The search
always requests 100 chunks, then hydrates full documents and removes repeated chunk
hits, keeping each document's first hit. Repeated chunks or concurrent deletions can
leave fewer than `top_k` documents. Use Haystack's native `FilterRetriever` over the
same store when filtering all documents instead of ranking a query.

Haystack's trusted-module policy also applies to serialized pipelines. Loading a
pipeline containing this adapter requires the application to trust the installed
`loom.integrations.haystack` module according to Haystack's configuration. The adapter
does not change that policy or register trust automatically. A pipeline constructed
directly from the imported component works as in the example.

## DSPy

`LoomKnowledgeRetriever` searches the namespace's documents (`knowledge.search`),
`LoomMemoryRetriever` its memories (`memory.search`) and `LoomCodeRetriever` the indexed
source (`code.search`). `LoomSaveLesson` saves one lesson with `memory.set`. Each retriever
is a retriever callable, the shape of DSPy's own `dspy.retrievers.Embeddings`: a program
calls it in `forward` and gets a `dspy.Prediction` whose `passages` are the texts, with
`sources`, `scores` and `metadata` in the same order, so the program can cite what it used.
`as_tool()` hands that search to `dspy.ReAct`, and `LoomSaveLesson.as_tool()` hands it the
save. Install with `pip install 'clickhouse-loom[dspy]==1.5.0'` (`dspy` 3.5.x).

```python
import dspy
from loom import SyncAgent
from loom.integrations.dspy import (
    LoomCodeRetriever,
    LoomKnowledgeRetriever,
    LoomMemoryRetriever,
    LoomSaveLesson,
)


class Answer(dspy.Module):
    def __init__(self, search: LoomKnowledgeRetriever) -> None:
        super().__init__()
        self.search = search
        self.respond = dspy.ChainOfThought("context, question -> answer")

    def forward(self, question: str) -> dspy.Prediction:
        found = self.search(question)
        return self.respond(context=found.passages, question=question)


with SyncAgent(org="acme", namespace="support") as agent:
    answer = Answer(LoomKnowledgeRetriever(agent, k=3))(question="Do annual plans refund?")
    code = LoomCodeRetriever(agent, k=3)
    react = dspy.ReAct(
        "question -> answer",
        tools=[
            LoomMemoryRetriever(agent, user_id="alice").as_tool(),
            code.as_tool(),
            LoomSaveLesson(agent).as_tool(),
        ],
    )
```

A call needs a `SyncAgent`; `await retriever.acall(query)` takes an `Agent` or a
`SyncAgent`. Pass `k=` to a call to override the retriever's own for that search.

The adapter does not use `dspy.configure(rm=...)` and `dspy.Retrieve`: DSPy 3.5's
`Retrieve` keeps only each passage's `long_text`, so the sources would be lost, and its
own retrievers (`dspy.retrievers.Embeddings`) are plain callables that a program calls or
hands to `dspy.ReAct` as a tool.

| Retriever                | passage                                                                   | source                                                                    | `metadata`                                                                                                 |
| ------------------------ | ------------------------------------------------------------------------- | ------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `LoomKnowledgeRetriever` | the chunk                                                                 | `<namespace>/<source_uri>#<chunk_idx>`                                    | `source_uri`, `chunk_idx`, `similarity`, `section`, `namespace`, `tags` and the [stale signal](#langchain) |
| `LoomMemoryRetriever`    | the memory text                                                           | `<namespace>/<memory_key>`                                                | `namespace`, `memory_key`, `memory_type`, `similarity`, `source`, `valid_at` when the row has one          |
| `LoomCodeRetriever`      | the unit's body, else its signature, description or symbol, else the path | `path:start-end#symbol`, and the hit's `namespace/` in front on a fan-out | `path`, `symbol`, `kind`, `start_line`, `end_line`, `namespace`, `score`                                   |

`scores` is each hit's similarity, rounded to four places. The document and memory
retrievers take the same search fields as the LangChain retrievers above (`k`, default 3,
`search_tags`, `uri_prefix`, `namespace_scope`, `search_kwargs`; `memory_type`, `user_id`,
`session_id`, `run_id`, `agent_id`, `honour_abstain`). When ClickHouse Loom abstains,
`LoomMemoryRetriever` returns no passages unless `honour_abstain=False`. A search error is
raised, not turned into an empty result. Session protection works as for the LangChain
retrievers.

`LoomCodeRetriever` sends the same search fields as `CodeClient.search`. `k` is `top_k`
(default 3). `path_prefix`, `namespaces` and `repo_group` are constructor fields, and
further fields go in `search_kwargs`; `k` and those constructor fields win. It sends a
blank `org` and no `namespace`, so ClickHouse Loom fills the deployment's code namespace,
the same default `CodeClient.search` uses. The search is a read the client makes on its
own, so it sends `automatic_per_item` and warns once per process when the answer left out
per-item documents the caller may read. When the answer abstains, it returns no passages
unless `honour_abstain=False`.

`LoomSaveLesson` writes one lesson under `dspy/<the first 20 hex of the sha256 of the
text>` (`key_prefix` changes the prefix). The same text is one memory. `files` lists
repository-relative paths the lesson is about; omit them and ClickHouse Loom keeps the
references it detects. The write waits for the conflict verdict (`wait_for_verdict`). A
write refused because the run read nothing and declared nothing is sent once more with
`labels: []`.

`as_tool()` returns a `dspy.Tool` named `loom_search_documents`, `loom_search_memories`,
`loom_search_code` or `loom_save_lesson` (pass `name=` to rename it). A search tool returns
one `[source] passage` line per hit. The lesson tool returns `saved <memory_key>` or
`noop <memory_key>`, and the conflict verdict when the answer has one. With a `SyncAgent`
the tool is sync; with an `Agent` it is async, for `dspy.ReAct`'s `acall`.

## OpenAI Agents SDK

`loom_tools` returns Loom's agent verbs as the OpenAI Agents SDK's `FunctionTool`s, so the
model keeps and reads long-term memory in Loom during a run. To use the tools without
`LoomSession`, install the published Python SDK with its `openai-agents` extra. In
`clickhouse-loom` 1.3.0 through 1.4.2 the extra installs `openai-agents` 0.24; later
releases allow 0.24 or 0.30.

```bash
pip install 'clickhouse-loom[openai-agents]==1.5.0'
```

Pass a connected [Loom agent](../../reference/python-sdk.md#construction), a model already
configured by your application and the authenticated user's stable ID. Store seat preferences
as `preference` memories for that agent and user. The read-only tool searches those memories
in the connected namespace, not shared definitions. Loom can return matches even when it
abstains. The tool discards those matches and skips hits below the confidence threshold.

```python
from agents import Agent as OpenAIAgent, Runner
from agents import Model, RunResult, function_tool
from loom import Agent


async def answer_seat_question(loom_agent: Agent, model: Model, user_id: str) -> RunResult:
    if not user_id or user_id in {"-", "*"} or user_id != user_id.strip():
        raise ValueError("An authenticated user ID is required")

    @function_tool
    async def recall_seat_preference(query: str) -> str:
        """Look up the authenticated user's seat preference."""
        matches = await loom_agent.memory.search(
            query,
            memory_type="preference",
            user_id=user_id,
            agent_id=loom_agent.agent,
            namespace_scope="this",
            auto_touch=False,
        )
        if not matches.abstain:
            for match in matches:
                if not match.below_threshold and match.content_excerpt:
                    return match.content_excerpt
        return "No reliable seat preference found."

    assistant = OpenAIAgent(
        name="assistant",
        model=model,
        instructions="Use recall_seat_preference. If it finds no reliable preference, say so.",
        tools=[recall_seat_preference],
    )
    return await Runner.run(assistant, "What type of seat do I usually prefer?")
```

The stock `loom_tools` adapter exposes Loom's `AgentTools`
([sessions and tools](../../reference/python-sdk.md#sessions-and-tools)): `loom_remember`
(`memory.set`), `loom_recall` (`memory.search`), `loom_ask` (`memory.ask`), `loom_offload`
and `loom_read_parked` (`context.offload`, `context.fetch`) and `loom_note`
(`working_memory.append`), with the same schemas and results in both SDKs. `user_id`,
`session_id` and `run_id` bind every call to one scope; `only=[...]` keeps a subset and
`max_result_chars` (8,000 by default) caps what a call returns (`loom_recall` leaves out
its lowest-ranked memories whole to fit, counted in `omitted`). The schemas have optional
parameters, so the tools are not strict. A call Loom refuses (a missing argument, a
rejected value, a server error) returns `<tool> failed: <message>` to the model, which can
correct the call; the run goes on.

`LoomSession` is the OpenAI Agents SDK's `Session` over Loom: a run given it reads and
extends the conversation history of one session there. Every process whose Loom agent has
the same name reads the same Python history for the same session id and user, and a
handoff between agents of one run keeps it. Python and TypeScript histories are separate
because the frameworks use different item formats.

The native session examples below use batch writes, which need the Loom 1.4.1 SDK and
server or later, with the server on the
[Postgres memory authority](../../operations/postgres.md).

Bind the application's existing protection family before constructing either
native session. The instance retains constructor and callback client families,
including after rebinding. Python also retains contributors active in the
callback's context. Use one instance per logical conversation family; restore it
with the same application-owned protection capsule. The native user and session
ids select history, without establishing protection authority. History reads and
additions are automatic work: a marked reply protects every contributor before
returning and suppresses later automatic calls. An initial complete history reply
may return; follow-up pages, hydration and batch writes stop. Explicit pop, clear
and model-selected tools remain available, with reply observation retained for the
session's manual deletions.

In your async application code, pass the `LoomSession` as `session=` to `Runner.run`:

```python
from loom.integrations.openai_agents import LoomSession

session = LoomSession(loom_agent, "trip-42", user_id="alice")
result = await Runner.run(assistant, "Book my usual seat to Lisbon", session=session)
```

| `Session`       | Loom                                                                                                                                                                                                                                                          |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `get_items`     | `memory.list` of the session's items, sorted by writer-generated key; `limit` (or `session_settings.limit`) keeps the latest after scanning the history; an item the list cuts at 2,048 characters, or sends without a value, is read whole with `memory.get` |
| `add_items`     | One `memory.append_batch` per call, each item an `episodic` row under `<key_prefix>/<nanoseconds>-<random>` with the item's JSON as its value                                                                                                                 |
| `pop_item`      | the latest item, read as `get_items(limit=1)` reads it, deleted with `memory.delete` and returned                                                                                                                                                             |
| `clear_session` | `memory.delete` of every item of the session                                                                                                                                                                                                                  |

Python and TypeScript additions require a server advertising
[`memory.append_batch`](../../reference/operations/memory.md#memoryappend_batch) and using the
Postgres memory authority. A nonempty call encodes every item before sending one request
of at most 1,000 items. Equal values remain distinct occurrences. A refused entry or an
existing key refuses the whole batch before any history is appended. An empty call sends
nothing. Discovery failures, an older replica's missing operation and storage refusals
propagate without a point-write or bulk-write fallback. Existing history remains readable
on older servers.

A committed batch whose publication is pending reports `PUBLICATION_PENDING` with
`committed=true`; it is not a rollback. Preserve the original request's idempotency key
when resolving an uncertain outcome. Do not retry as a fresh addition or delete earlier
items to compensate. These append guarantees do not make concurrent history paging,
`pop_item` or `clear_session` atomic.

An `episodic` memory is not embedded, so an item is never merged with or judged against
another row. Repeated values remain separate occurrences in both SDKs' batches.
A read fails if an item
disappears before its full value can be fetched. Items are stored under a Loom session derived from
the user and the session id (`oai-py-` and a digest of the pair in Python, `oai-ts-`
in TypeScript). Keys follow writer clocks; independent writers do not share a server
sequence. Reads, `pop_item` and `clear_session` scan the whole history: server arrival
times cannot bound keys from different writer clocks. The history is the user's:
unset, `user_id` writes the namespace's shared
rows; an empty or `-` user raises `ValueError`. To keep what a conversation
established beyond its history, give the model `loom_remember`, or send the turns to
`memory.set_from_messages`.

| `LoomSession` argument | Default         | Effect                                                          |
| ---------------------- | --------------- | --------------------------------------------------------------- |
| `agent`                | required        | the `loom.Agent` the session calls                              |
| `session_id`           | required        | the session's id                                                |
| `user_id`              | none            | the end user the history belongs to                             |
| `key_prefix`           | `openai-agents` | the items' key prefix                                           |
| `session_settings`     | the SDK's       | `limit`: the default number of latest items `get_items` returns |

For a TypeScript tool without `LoomSession`, install the published SDK, the supported OpenAI
Agents SDK peer and Zod. `@clickhouse/loom` 1.3.0 through 1.4.2 accept `@openai/agents`
0.22; later releases accept 0.22 or 0.25.

```bash
npm install @clickhouse/loom@1.5.0 '@openai/agents@>=0.22.0 <0.23.0' zod@4
```

`loomTools(agent, scope)` from `@clickhouse/loom/integrations/openai-agents` exposes
the stock tools described above. The read-only tool below instead searches only
preferences for the connected agent and authenticated user, and does not pass
abstaining or below-threshold matches to the model.

```ts
import type { Agent as LoomAgent } from "@clickhouse/loom";
import { Agent as OpenAIAgent, type Model, tool } from "@openai/agents";
import { z } from "zod";

function createSeatAssistant(loomAgent: LoomAgent, model: Model, userId: string) {
  const edgeWhitespace = /^[\s\u0085\u001c-\u001f]|[\s\u0085\u001c-\u001f]$/u;
  if (!userId || userId === "-" || userId === "*" || edgeWhitespace.test(userId)) {
    throw new Error("An authenticated user ID is required");
  }

  const recallSeatPreference = tool({
    name: "recall_seat_preference",
    description: "Look up the authenticated user's seat preference.",
    parameters: z.object({ query: z.string() }),
    async execute({ query }) {
      const { abstain, results } = await loomAgent.call(
        "memory.search",
        {
          query,
          memory_type: "preference",
          scope: "private",
          namespace_scope: "this",
          read_scope: "own_user",
          auto_touch: false,
        },
        { userId },
      );
      const match = abstain
        ? undefined
        : results.find((hit) => !hit.below_threshold && hit.content_excerpt);
      return match?.content_excerpt ?? "No reliable seat preference found.";
    },
  });

  return new OpenAIAgent({
    name: "assistant",
    model,
    instructions: "Use recall_seat_preference. If it finds no reliable preference, say so.",
    tools: [recallSeatPreference],
  });
}
```

Pass your connected Loom agent, configured model and authenticated user ID:

```ts
import { run } from "@openai/agents";

const assistant = createSeatAssistant(agent, model, userId);
const result = await run(assistant, "What type of seat do I usually prefer?");
```

For the TypeScript session example, build and install the SDK from the same checkout as
the server using the [SDK source instructions](../../../sdk/typescript/README.md), with
the same `@openai/agents` peer. `new LoomSession(agent, sessionId, { userId, keyPrefix })`
is the TypeScript `Session`, over its native item format and separate session rows. The
user is fixed when the session is constructed. Binary image and file tool results keep
their bytes and media information when stored and read back:

```ts
import { LoomSession } from "@clickhouse/loom/integrations/openai-agents";

const session = new LoomSession(agent, "trip-42", { userId });
const result = await run(assistant, "What type of seat do I usually prefer?", { session });
```

## CrewAI

`LoomCrewMemory` is a `crewai.memory.Memory`, so a crew takes it as `memory=` and its
agents share the namespace's memory. Set it on the `Crew`, not on an `Agent`: when CrewAI
copies a crew (`kickoff_for_each`, `train`, `test`) it rebuilds each agent's memory as its
own `Memory`, with a local store, and keeps only the crew's. Agents search documents
and the code index, and save one fact, with [`loom_tools`](crewai.md). Install with
`pip install 'clickhouse-loom[crewai]==1.5.0'` (`crewai` 1.15, Python 3.11 to 3.13).

Create fresh agents and tasks for each run. Assign tasks only to agents from that run:
CrewAI updates each agent's crew reference when it starts. Pass the authenticated user's
ID and the conversation's
[session protection](../../reference/python-sdk.md#session-protection). Reuse the protection
when the conversation resumes. If the conversation is already protected, entering the
automatic scope raises `AutomaticCaptureSuppressed` before kickoff.

```python
from crewai import Agent as CrewAgent
from crewai import Crew, CrewOutput, Task
from loom import SyncAgent
from loom.integrations.crewai import LoomCrewMemory
from loom.session_protection import SessionProtection


def run_crew(
    agents: list[CrewAgent],
    tasks: list[Task],
    user_id: str,
    protection: SessionProtection,
) -> CrewOutput:
    if not user_id or user_id in {"-", "*"} or user_id != user_id.strip():
        raise ValueError("Crew memory needs an authenticated user ID")

    with SyncAgent(org="acme", namespace="research", session_protection=protection) as loom_agent:
        memory = LoomCrewMemory(agent=loom_agent, user_id=user_id)
        crew = Crew(agents=agents, tasks=tasks, memory=memory)
        with protection.automatic():
            return crew.kickoff()
```

Do not share a `LoomCrewMemory` across conversations. Bind each adapter to its
conversation's logical session family. Constructor and callback contributors remain bound after client rebinding,
including contributors seen by `extract_memories`. Inside an application-owned automatic
scope, protected contributors refuse recall and capture before HTTP. Recalled protection
is observed before matches return to the crew. Native memory tools called outside an
automatic scope remain explicit. `user_id` and the native `private` flag do not select
session protection.

| A crew run asks memory to                               | Loom                                                                                                                                                                                                  |
| ------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| recall what bears on a task (`recall`)                  | `memory.search` of the namespace the crew writes to; nothing when Loom abstains, `score` is the similarity                                                                                            |
| extract facts from a task's output (`extract_memories`) | the output, unchanged: Loom extracts on write                                                                                                                                                         |
| save them (`remember_many`)                             | `memory.set_from_messages`, deferred by default; Loom resolves duplicates and conflicts                                                                                                               |
| save one fact, from the memory tools (`remember`)       | one `memory.set` under `crewai/<first 20 hex of sha256(text)>`; a save of several items goes through `remember_many`                                                                                  |
| search documents (`loom_search_documents`)              | `knowledge.search` of the agent's namespace, as a read the client makes on its own                                                                                                                    |
| search one code namespace (`loom_search_code`)          | `code.search` with `bodies` `preview` (up to three files, up to three verified numbered lines each), `rerank` `none` and `llm_legs` `none`; the model chooses the call, so it sends no automatic mark |
| save one fact from the model (`loom_save_memory`)       | the same `memory.set` key as `remember`; the text says `saved` only when the answer stored a row; the model chooses the call                                                                          |

CrewAI's own `Memory` analyses every save with an LLM, embeds it with its embedder and
keeps it in a local store; `LoomCrewMemory` needs none of them, since ClickHouse Loom
embeds and extracts on the server. CrewAI's `StorageBackend` searches by an embedding
vector the framework computes. `LoomCrewMemory` does not implement it: the crew takes a
`Memory`, and Loom embeds the query. `tags` and the `categories` of a save become Loom tags; a recall
keeps memories carrying any of `tags` and any of its `categories`; when both are given,
the categories narrow the best `5 × limit` matches (at least 50, at most 500), and only
fact hits carrying one of them are kept. The scope tree, slices, record listing, `update`
and private records (`private=True`) are not offered and raise, and so do `reset` and
`forget`: Loom deletes a memory when its key is named (`memory.delete`) or through
[erasure](../memory/retention-and-erasure.md). `scope`, `root_scope`, `metadata`,
`importance` and `source` are not kept or used, and a `read_only` memory saves nothing.
Crews call their memory synchronously, so the adapter takes a `SyncAgent`. Do not
checkpoint a crew that holds this memory: CrewAI saves the memory as its own `Memory` and
restores that, with a local store.

| Field            | Default  | Effect                                                                                          |
| ---------------- | -------- | ----------------------------------------------------------------------------------------------- |
| `agent`          | required | the `SyncAgent` the memory calls                                                                |
| `user_id`        | none     | the end user the memories belong to; unset, recalls read every user's memories in the namespace |
| `tags`           | none     | stamped on every save; recalls keep memories carrying any of them                               |
| `honour_abstain` | `True`   | leave out memories below Loom's floor; nothing when Loom abstains                               |
| `defer`          | `True`   | queue the extraction on the server instead of waiting                                           |
| `key_prefix`     | `crewai` | key prefix of `remember`'s saves                                                                |

## AutoGen

`LoomMemory` implements AutoGen's `Memory` protocol (`autogen_core.memory`), which an
`AssistantAgent` takes as `memory=[...]`. Install with
`pip install 'clickhouse-loom[autogen]' autogen-agentchat`. The Loom extra installs
`autogen-core`; `autogen-agentchat` provides `AssistantAgent`.

Run this example inside an async function. `model_client` is the application's
AutoGen model client, and `protection` is its `SessionProtection` for the conversation.

```python
from autogen_agentchat.agents import AssistantAgent
from autogen_core.memory import MemoryContent, MemoryMimeType
from loom import Agent
from loom.integrations.autogen import LoomMemory

async with Agent(org="acme", namespace="support", session_protection=protection) as loom_agent:
    memory = LoomMemory(loom_agent, user_id="alice")
    await memory.add(
        MemoryContent(content="Alice prefers aisle seats", mime_type=MemoryMimeType.TEXT)
    )
    assistant = AssistantAgent("assistant", model_client=model_client, memory=[memory])
    result = await assistant.run(task="Which seat should I book?")
```

| AutoGen          | Loom                                                                                                                                                                                                                                                                                                                                                                |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `add`            | one `memory.set` under `autogen/<first 20 hex of sha256(text)>` of the stripped text; text and JSON content, not bytes or images; `metadata` and `mime_type` are not kept                                                                                                                                                                                           |
| `query`          | `memory.search` of the namespace it writes to; with `honour_abstain`, leaves out memories below Loom's floor and returns nothing when Loom abstains; each result's metadata carries `memory_key`, `memory_type`, `similarity`, `source` and `valid_at` when the row has one; inside `family.automatic()`, an [automatic read](#per-item-content-in-automatic-reads) |
| `update_context` | once per turn, before the agent's first model call: the search `query` makes, as an [automatic read](#per-item-content-in-automatic-reads), with the latest user message (its text parts when multimodal), the matches added as one system message                                                                                                                  |
| `clear`          | raises: Loom deletes a memory when its key is named (`memory.delete`) or through [erasure](../memory/retention-and-erasure.md)                                                                                                                                                                                                                                      |

| `LoomMemory` argument | Default   | Effect                                                                                    |
| --------------------- | --------- | ----------------------------------------------------------------------------------------- |
| `agent`               | required  | the `loom.Agent` the memory calls; AutoGen awaits its memory, so a `SyncAgent` is refused |
| `user_id`             | none      | the end user the memories belong to; unset, a `query` reads every user's memories         |
| `tags`                | none      | stamped on every `add`; a `query` keeps memories carrying any of them                     |
| `top_k`               | 5         | memories per `query`, at least 1 and capped at 500                                        |
| `honour_abstain`      | `True`    | leave out memories below Loom's floor; nothing when Loom abstains                         |
| `key_prefix`          | `autogen` | the prefix of `add`'s keys                                                                |

An `AssistantAgent` holding a `LoomMemory` cannot be dumped with `dump_component`: the Loom
agent and its credential are not component config.

Bind one memory instance per conversation to its application-owned `SessionProtection`
family. Constructor and callback contributors remain bound across context exit and
client rebinding. `update_context` snapshots them before awaiting native messages and
runs as automatic work. A marked recall is durably observed before system-message
injection; later automatic work stops. Direct `query` and `add` remain explicit unless
their caller owns automatic work, while their responses still observe known families.
Native user and session ids do not select protection.

## AG2

An AG2 agent gets context through assembly policies, which run before each model call, and
acts through tools. `LoomRecallPolicy` is a policy that adds the Loom memories matching the
latest user message to the prompt, and `loom_tools` returns Loom's agent verbs as AG2 tools,
the same `AgentTools` as the [OpenAI Agents SDK](#openai-agents-sdk) adapter, so the model
writes memories with `loom_remember`. Install with
`pip install 'clickhouse-loom[ag2]==1.5.0'`. In `clickhouse-loom` 1.3.0 through 1.4.2 the
extra installs `ag2` 1.3.x; later releases allow 1.3.x or 1.4.x. This uses the `ag2` API.
Use the [AutoGen](#autogen) integration for `autogen_agentchat` agents; neither adapter
supports the legacy `autogen` API.

In this example, `config` is the application's AG2 model configuration and
`protection` is its `SessionProtection` instance for this conversation.

```python
from ag2 import Agent as AG2Agent, Middleware
from ag2.assembly import AssemblerMiddleware
from loom import Agent
from loom.integrations.ag2 import LoomRecallPolicy, loom_tools

async with Agent(org="acme", namespace="support", session_protection=protection) as loom_agent:
    recall = LoomRecallPolicy(loom_agent, user_id="alice")
    assistant = AG2Agent(
        "assistant",
        config=config,
        tools=loom_tools(loom_agent, user_id="alice"),
        middleware=[Middleware(AssemblerMiddleware, policies=[recall])],
    )
    reply = await assistant.ask("Book my usual seat to Lisbon")
```

| `LoomRecallPolicy` argument | Default  | Effect                                                                                               |
| --------------------------- | -------- | ---------------------------------------------------------------------------------------------------- |
| `agent`                     | required | the `loom.Agent` the policy searches with; the policy awaits its search, so a `SyncAgent` is refused |
| `user_id`                   | none     | the end user whose memories to read; unset, every user's memories in the namespace                   |
| `tags`                      | none     | keep memories carrying any of them                                                                   |
| `top_k`                     | 5        | memories per model call, at least 1 and capped at 500                                                |
| `honour_abstain`            | `True`   | leave out memories below Loom's floor; nothing when Loom abstains                                    |

The policy runs `memory.search` of the namespace it is bound to before each model call of
a turn, with the text of the latest request a user sent (a framework inbox message is not
one), and adds the matches as one prompt block, or nothing. It only reads; the model
writes through `loom_remember`. `loom_tools` binds `user_id`, `session_id` and `run_id` to
every call and takes `only=[...]` and `max_result_chars` (8,000 by default; `loom_recall`
leaves out its lowest-ranked memories whole to fit, counted in `omitted`). A call Loom
refuses is a tool error whose text is `<tool> failed: <message>`, in place of the
traceback AG2 sends for an exception, and the run goes on. Put the policy before a
trimming policy (`SlidingWindowPolicy`, `TokenBudgetPolicy`), which can cut the user's
request out of the events the policy reads. Those policies trim events, not the prompt, so
`top_k` is what bounds the memory block.

Use one recall policy per conversation, with its Loom client bound to the
application-owned `SessionProtection` family. The policy retains constructor and
callback contributors across context exit and client rebinding. Native user and session
ids do not select protection. A protected contributor stops automatic recall with
`AutomaticCaptureSuppressed` before dispatch. A marked recall is durably observed before
its content reaches the current prompt; later automatic recalls stop. Model-selected
`loom_tools` calls remain explicit operations.

Find more projects using AG2 in [Build with AG2](https://github.com/ag2ai/build-with-ag2).

## Microsoft Agent Framework

`LoomContextProvider` implements Agent Framework's `ContextProvider`, which an `Agent` takes
in `context_providers=[...]`: before each run it adds the Loom memories that match the
user's input to the run's instructions, and after the run it sends the turn's text to Loom,
which extracts the facts. Install with
`pip install 'clickhouse-loom[agent-framework]==1.5.0' 'opentelemetry-api!=1.46.0'`;
`agent-framework-core` 1.26 fails to import on `opentelemetry-api` 1.46.0, which the extra
excludes only in releases after 1.4.2. In `clickhouse-loom` 1.3.0 through 1.4.2 the extra
installs `agent-framework-core` 1.26.x; later releases allow 1.26.x or 1.29.x. Agent
Framework succeeds AutoGen; a new project uses this provider, and the [AutoGen](#autogen)
memory stays for AutoGen projects.

Configure the [Loom SDK connection](../../reference/python-sdk.md#construction) and
replace `acme` and `support` with your organization and namespace. Await
`run_first_turn` with your configured Agent Framework chat client, the conversation's
`SessionProtection`, the authenticated user's ID, and the user's message.

```python
from agent_framework import Agent, SupportsChatGetResponse
from loom import Agent as LoomAgent
from loom.integrations.agent_framework import LoomContextProvider
from loom.session_protection import SessionProtection


async def run_first_turn(
    chat_client: SupportsChatGetResponse,
    protection: SessionProtection,
    user_id: str,
    message: str,
) -> str:
    if not user_id or user_id in {"-", "*"} or user_id != user_id.strip():
        raise ValueError("The memory provider needs an authenticated user ID")

    async with LoomAgent(
        org="acme", namespace="support", session_protection=protection
    ) as loom_agent:
        agent = Agent(
            client=chat_client,
            instructions="You are a helpful assistant.",
            context_providers=[LoomContextProvider(loom_agent, user_id=user_id)],
        )
        session = agent.create_session()
        result = await agent.run(message, session=session)
        return result.text
```

For more turns in the same conversation, call `agent.run` inside the same `async with`
block and pass the existing `session` each time.

The agent keeps its own conversation history: for a run given a session, with no history
provider configured and a client that does not store the conversation itself, it adds its
in-memory one beside Loom's provider. Loom holds the memories across sessions. A caller
that passes the whole conversation to each run sends Loom only the turn after its last
assistant message. Inside an `AgentLoopMiddleware` loop, the turn is sent once, when the loop
ends, without the loop's own prompts: the user's input and every reply, or only the last reply
when the loop streams or returns its final response only. Each iteration recalls for its own
input, so after the first the memories match the loop's prompt, not the user's request.

| Agent Framework | Loom                                                                                                                                                                                                                                                         |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `before_run`    | `memory.search` with the run's latest user message; with `honour_abstain`, leaves out memories below Loom's floor and adds nothing when Loom abstains; the matches are added as one block of instructions                                                    |
| `after_run`     | the user text of the run's new turn and the assistant text of its response, sent to `memory.set_from_messages` (400 messages a call, the op's cap), where Loom extracts the facts and resolves duplicates and conflicts; tool calls and results are not sent |

Extraction runs under a Loom session derived from the user and the Agent Framework session
(`maf-` and a digest of the pair): Loom files a turn's verbatim chunks by session alone, and
a caller may choose its session ids.

With an application-owned `SessionProtection` bound to the Loom agent, use one
provider per logical conversation family. The provider retains constructor and callback
contributors, including ambient automatic contributors, across callbacks and client
rebinding. Native user and session ids provide routing, not protection authority. The
application reopens the same durable capsule when restoring a family.

A first marked recall can reach the model after durable protection. Later automatic
recall and extraction raise `AutomaticCaptureSuppressed`; a marked extraction response
stops later batches. Suppression after the model answers fails the run without undoing
that answer or any tool effects.

| `LoomContextProvider` argument | Default  | Effect                                                                                                                                                                                      |
| ------------------------------ | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `agent`                        | required | the `loom.Agent` the provider calls; Agent Framework awaits its providers, so a `SyncAgent` is refused                                                                                      |
| `user_id`                      | none     | the end user the memories belong to; unset, recall reads all namespace memories the token permits and extraction writes shared rows; empty, `-` or whitespace-padded ids raise `ValueError` |
| `source_id`                    | `loom`   | the provider's id in Agent Framework's attribution                                                                                                                                          |
| `top_k`                        | 5        | memories per run, from 1 to 500                                                                                                                                                             |
| `honour_abstain`               | `True`   | leave out memories below Loom's floor; nothing when Loom abstains                                                                                                                           |
| `defer`                        | `True`   | queue the extraction on the server instead of waiting                                                                                                                                       |

## Claude API memory tool

The Claude API memory tool (`memory_20250818`) lets Claude keep files under `/memories`
across conversations, and the application runs its commands. `AsyncLoomMemoryTool` (over a
`loom.Agent`) and `LoomMemoryTool` (over a `loom.SyncAgent`) subclass the `anthropic` SDK's
memory tool bases and run those commands against Loom: each file is a Loom document, so
every agent of the namespace reads the same files, `knowledge.search` finds what they say,
and the files stay in the Loom deployment. Install with
`pip install 'clickhouse-loom[claude-memory]==1.5.0'`. In `clickhouse-loom` 1.3.0 through
1.4.2 the extra installs `anthropic` 2.11.x; later releases allow 2.11.x or 2.25.x.

```python
import anthropic
from loom import Agent
from loom.integrations.claude_memory import AsyncLoomMemoryTool

client = anthropic.AsyncAnthropic()
async with Agent(org="acme", namespace="support") as loom_agent:
    memory = AsyncLoomMemoryTool(loom_agent, store="alice")
    runner = client.beta.messages.tool_runner(
        model="claude-opus-5-5",
        max_tokens=16000,
        tools=[memory],
        messages=[{"role": "user", "content": "Remember that I prefer aisle seats"}],
    )
    async for message in runner:
        ...
```

In TypeScript, `loomMemoryTool(agent, { store }, extras)` returns the SDK's `betaMemoryTool`
(with `extras` such as `cache_control`) over the same documents. `@anthropic-ai/sdk` is an
optional peer dependency: 1.8.x or 1.11.x in `@clickhouse/loom` 1.3.0 through 1.4.2, and
1.8.x, 1.11.x or 1.25.x in later releases. Install the SDK and native peer with
`npm install @clickhouse/loom@1.5.0 '@anthropic-ai/sdk@>=1.11.0 <1.12.0'`:

```ts
import { loomMemoryTool } from "@clickhouse/loom/integrations/claude-memory";

const memory = loomMemoryTool(agent, { store: "alice" });
// client.beta.messages.toolRunner({ model, max_tokens, tools: [memory], messages })
```

`loomMemoryHandlers(agent, { store })` returns the six command handlers alone, for a loop that
dispatches the tool's calls itself.

A file `/memories/<path>` is the document `loom-memory://<store>/memories/<path>`, tagged
`claude-memory:<store>`; directories are the paths' prefixes. Both SDKs read and write the
same documents and answer each command with the same text: the text the Python SDK's local
memory tool answers, except that a directory view lists paths without sizes and that two
refusals are Loom's own (an empty `old_str`, and a path under a file).

| Command       | Loom                                                                                                                                                                              |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `view`        | a file: `knowledge.get`, its lines numbered, `view_range` honoured; a directory: `knowledge.list` of the store's tag, its files and directories two levels deep                   |
| `create`      | `knowledge.upsert` of the text; refused when the file or a directory of that path exists                                                                                          |
| `str_replace` | `knowledge.get`, then `knowledge.upsert` with the one occurrence replaced; refused when `old_str` is empty, does not appear, or appears more than once                            |
| `insert`      | `knowledge.get`, then `knowledge.upsert` with the line inserted at `insert_line`                                                                                                  |
| `delete`      | `knowledge.bulk_delete` of the file, or of every file under the directory, 500 a call                                                                                             |
| `rename`      | each file under the old path copied to the new one, then `knowledge.bulk_delete` of the old; refused when the destination exists; a failure partway leaves the copies made so far |

Every path must be `/memories` or under it, after `.` and `..` are resolved; any other path
is refused before Loom is called. A refusal is a `ToolError`, which the tool runner returns
to Claude as an error result. An edit reads the file and writes it back, so two agents that
edit one file at once keep the later write, as with the SDK's local memory tool; a
directory view, delete or rename that pages while another agent rewrites a file under it
can miss that file.

| Argument | Default   | Effect                                                                                                 |
| -------- | --------- | ------------------------------------------------------------------------------------------------------ |
| `agent`  | required  | a `loom.Agent` for `AsyncLoomMemoryTool` and `loomMemoryTool`, a `loom.SyncAgent` for `LoomMemoryTool` |
| `store`  | `default` | the file tree, one path segment: one per application, or per user                                      |

A store is not a boundary: every reader of the namespace can read every store's documents.
Give each user their own namespace when users must not read each other's files.

## Google ADK

`LoomMemoryService` implements ADK's `BaseMemoryService`, which a `Runner` takes as
`memory_service=`. ADK's own memory tools read it: `preload_memory` searches with the
user's message before each model call and adds the matches to the prompt, and
`load_memory` lets the model search. A callback saves each turn. Install with
`pip install 'clickhouse-loom[google-adk]==1.5.0'`. In `clickhouse-loom` 1.3.0 through 1.4.2
the extra installs `google-adk` 2.14.x; later releases allow 2.14.x or 2.17.x.

```python
from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import preload_memory
from google.genai import types
from loom import Agent
from loom.integrations.google_adk import LoomMemoryService


async def save_turn(ctx):
    turn = [e for e in ctx.session.events if e.invocation_id == ctx.invocation_id]
    await ctx.add_events_to_memory(events=turn)


async with Agent(org="acme", namespace="support") as loom_agent:
    sessions = InMemorySessionService()
    runner = Runner(
        app_name="support",
        agent=LlmAgent(
            name="assistant",
            model="gemini-flash-latest",
            tools=[preload_memory],
            after_agent_callback=save_turn,
        ),
        session_service=sessions,
        memory_service=LoomMemoryService(loom_agent, app_name="support"),
    )
    session = await sessions.create_session(app_name="support", user_id="alice")
    message = types.Content(role="user", parts=[types.Part(text="I prefer aisle seats")])
    async for event in runner.run_async(
        user_id="alice", session_id=session.id, new_message=message
    ):
        ...
```

ADK scopes memory by app and user. Loom's authorization boundary is the namespace:
a write can merge with another agent's row for the same user, so apps sharing a
namespace also share that user's memory context. A service therefore serves one ADK
app, named by `app_name`, in the namespace of its Loom agent, and refuses a call for
another app; give each app its own namespace and service. The ADK user is the Loom
`user_id`; empty, `-`, `*` and whitespace-padded ids raise `ValueError`.
Extraction runs under a Loom session derived from the user and the ADK session (`adk-`
and a digest of the pair): Loom files a turn's verbatim chunks by session alone, and ADK
makes a session id unique per user only. A search reads all of the user's memories in the
namespace, from every session. Remaining result slots hold up to 100 knowledge documents shared by
the app namespace; documents carry no fact-deletion id.

The Python service retains the application-owned `SessionProtection` families present
at construction and method entry. Use one service per logical session family; native
app, user and session ids do not select protection. Inside `family.automatic()`, a
protected contributor suppresses further content requests, including later extraction
batches and the optional knowledge search. If that second search is suppressed after
a marked memory result, the callback raises `AutomaticCaptureSuppressed` and returns
no memory response. Calls outside automatic context remain explicit and observe
responses through the retained families. Exact deletion remains a reference operation.

| ADK                     | Loom                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `add_session_to_memory` | the text of the session's events, without the ones a rewind took back, sent to `memory.set_from_messages` (400 messages a call, the op's cap); Loom extracts the facts and resolves duplicates and conflicts. A session added again is extracted again, so a callback that runs every turn, as `after_agent_callback` does, saves that turn's events, as in the example                                                                                                                                                               |
| `add_events_to_memory`  | the same for the events given, such as the latest turn; a call without a `session_id` raises `ValueError`, since Loom files a turn's verbatim chunks by session. A turn saved before a later rewind keeps its memories: the app deletes its facts by the ids a search returns, and its verbatim passages stay until [erasure](../memory/retention-and-erasure.md) removes them                                                                                                                                                        |
| `add_memory`            | one `memory.set` per entry with text (an entry without text is skipped) under `<key_prefix>/<first 20 hex of sha256(user and text)>`, its `timestamp` as the memory's `valid_at` when it is ISO 8601 (one without a zone is read as local time, as ADK writes its own)                                                                                                                                                                                                                                                                |
| `search_memory`         | `memory.search` of the user's memories, followed by `knowledge.search` for remaining slots; with `honour_abstain`, leaves out memories below Loom's floor and abstaining memory results; each memory entry's `custom_metadata` carries `similarity` and `source`, and its `timestamp` is `valid_at` when the row has one. A knowledge entry's `custom_metadata` carries `source: "knowledge"`, `source_uri`, `chunk_idx` and the [stale signal](#langchain)                                                                           |
| `delete_memory`         | the entry id carries its key, session, writer and searched version. `memory.delete_version` deletes that exact row only; a rewritten or missing version is a no-op. Passages, summaries, knowledge hits and facts without writer/version metadata have no deletion id. Use [erasure](../memory/retention-and-erasure.md) for their content. A call without an id does nothing. Adding the session again can extract the fact again; [`blacklist.add`](../memory/conflicts-and-refusal.md#refusal-the-blacklist) refuses future writes |

Events keep their text parts only: the model's thoughts and tool calls and results are not
sent, and neither is `custom_metadata` or an entry's `author` and `id`.

| `LoomMemoryService` argument | Default  | Effect                                                                                         |
| ---------------------------- | -------- | ---------------------------------------------------------------------------------------------- |
| `agent`                      | required | the `loom.Agent` the service calls; ADK awaits its memory service, so a `SyncAgent` is refused |
| `app_name`                   | required | the ADK app the service serves; a call for another app raises `ValueError`                     |
| `top_k`                      | 10       | memories per search, from 1 to 500                                                             |
| `honour_abstain`             | `True`   | filter the memory leg below Loom's floor or on abstention; knowledge remains available         |
| `defer`                      | `True`   | queue the extraction on the server instead of waiting for it                                   |
| `key_prefix`                 | `adk`    | the prefix of `add_memory`'s keys; an empty one is refused                                     |

The TypeScript service implements ADK's `BaseMemoryService` interface
(`npm install @clickhouse/loom@1.5.0 @google/adk@~2.5`; its dependencies need Node 22.17 or
later). `@clickhouse/loom` 1.3.0 through 1.4.2 accept `@google/adk` 2.5; later releases
accept 2.5 or 2.7. It exposes `addSessionToMemory` and `searchMemory`; that interface has no
individual-memory deletion or event-append method. Both SDKs use the same derived Loom
session for the same user and ADK session id. TypeScript options are `appName`, `topK`,
`honourAbstain` and `defer`, with the Python defaults.

```ts
import { InMemorySessionService, LlmAgent, PRELOAD_MEMORY, Runner } from "@google/adk";
import { LoomMemoryService } from "@clickhouse/loom/integrations/google-adk";

const sessions = new InMemorySessionService();
const memory = new LoomMemoryService(loomAgent, { appName: "support" });
const runner = new Runner({
  appName: "support",
  agent: new LlmAgent({ name: "assistant", model: "gemini-flash-latest", tools: [PRELOAD_MEMORY] }),
  sessionService: sessions,
  memoryService: memory,
  autoCreateSession: true,
});
for await (const event of runner.runAsync({
  userId: "alice",
  sessionId: "travel",
  newMessage: { role: "user", parts: [{ text: "I prefer aisle seats" }] },
})) {
  /* consume the turn */
}
const session = await sessions.getSession({
  appName: "support",
  userId: "alice",
  sessionId: "travel",
});
if (session) await memory.addSessionToMemory(session);
```

Save a completed TypeScript session once. Saving it again extracts it again; the
TypeScript interface has no per-turn append operation. ADK's in-memory session
service in these examples holds the running conversation only; Loom stores the
extracted memories and searchable documents in the user's deployment.

## Agno

`LoomMemoryDb` implements Agno's `BaseDb` user-memory methods for one user and store.
Install with `pip install 'clickhouse-loom[agno]==1.5.0'`. In `clickhouse-loom` 1.3.0
through 1.4.2 the extra installs `agno` 3.2.x; later releases allow 3.2.x or 3.3.x. Pass the
database to a `MemoryManager`; configure the agent's session database separately if needed.

```python
from agno.db.schemas.memory import UserMemory
from agno.memory import MemoryManager
from loom import SyncAgent
from loom.integrations.agno import LoomMemoryDb

with SyncAgent(org="acme", namespace="support", agent="assistant") as loom_agent:
    manager = MemoryManager(db=LoomMemoryDb(loom_agent, user_id="alice"))
    manager.add_user_memory(UserMemory(memory="Prefers aisle seats"), user_id="alice")
    memories = manager.get_user_memories(user_id="alice")
```

The database stores each native memory, including its id, topics, agent/team attribution,
input, feedback and timestamps, as an episodic Loom row. This keeps native identifiers
and updates intact without fact extraction or semantic duplicate merging. The native
JSON payload follows Loom's sensitivity classification; epoch timestamps can receive
a contact-detail label. Rows stay in
the user's Loom deployment; the adapter adds no database, cache or vector store.

Use one `LoomMemoryDb` per end user. An omitted user in a database method means its
bound user; a different user is refused. Agno's manager defaults an omitted user to
`default`, so pass the user to manager calls as in the example. Optional `store=`
(default `default`) separates applications sharing that user. Keys and the derived
Loom session include both user and store digests. Separate namespaces and restricted
tokens remain the boundary for mutually untrusted applications.

Bind one database per conversation to its application-owned `SessionProtection`
family. Constructor and callback contributors remain bound across context exit and
client rebinding. Automatic invocations join those retained contributors, so a protected
family stops later automatic reads and writes before dispatch. Explicit database calls
remain explicit after the automatic invocation ends, and every response still observes
the known families. Native user and store ids do not select protection.

The database implements single/bulk upsert, get, list, content/topic/agent/team filters,
sorting, pagination, topic listing, statistics and deletion. Reads hydrate full values
and page through the bound store. Filters and sorting run over those rows locally;
large stores therefore incur a full read. `clear_memories` clears only this bound store
and user. Concurrent writes of one native id keep the later write; a bulk write or
clear can partially finish when a request fails. Other `BaseDb` capabilities, including
sessions, tracing and evaluation storage, raise `NotImplementedError`.

Agno's memory manager can make model calls when it extracts or edits memories. This
adapter makes no model call itself; its tests supply native memory objects directly.

## Pydantic AI

Pydantic AI extends an agent through tools and toolsets. `loom_toolset` returns Loom's
agent verbs as a `FunctionToolset`, the same `AgentTools` as the
[OpenAI Agents SDK](#openai-agents-sdk) adapter. Install with
`pip install 'clickhouse-loom[pydantic-ai]'`. Install the `pydantic-ai-slim` extra for
your model's provider, such as `pydantic-ai-slim[anthropic]`.

Configure the [Loom SDK connection](../../reference/python-sdk.md#construction) and
replace `acme` and `support` with your organization and namespace. Await `recall_seat`
with your configured Pydantic AI model and the authenticated user's ID. The example
exposes only the recall tool; it does not give the model a memory write tool.

```python
from loom import Agent
from loom.integrations.pydantic_ai import loom_toolset
from pydantic_ai import Agent as PydanticAgent
from pydantic_ai.models import Model


async def recall_seat(model: Model, user_id: str) -> str:
    if not user_id or user_id in {"-", "*"} or user_id != user_id.strip():
        raise ValueError("Recall needs an authenticated user ID")

    async with Agent(org="acme", namespace="support") as loom_agent:
        assistant = PydanticAgent(
            model,
            instructions="Search memory for the user's seat preference before answering.",
            toolsets=[loom_toolset(loom_agent, user_id=user_id, only=["loom_recall"])],
        )
        result = await assistant.run("Which seat do I usually choose?")
        return result.output
```

`user_id`, `session_id` and `run_id` bind every call to one scope; `only=[...]` keeps a
subset and `max_result_chars` (8,000 by default) caps what a call returns (`loom_recall`
leaves out its lowest-ranked memories whole to fit, counted in `omitted`). A call Loom
refuses raises Pydantic AI's `ToolFailed` with `<tool> failed: <message>`: the model reads
it as a failed tool result and the run goes on, where any other exception would fail the
run. The toolset's tools await the Loom agent's calls, so it takes a `loom.Agent` and
refuses a `SyncAgent`. Message history stays with the caller, who passes it to each run as
`message_history`.

## Mastra

`loomTools(agent, scope)` returns Loom's agent verbs as Mastra tools built with
`createTool`, keyed by name as a Mastra `Agent` takes them: the same `AgentTools` as the
[OpenAI Agents SDK](#openai-agents-sdk) adapter. `@mastra/core` is an optional peer
dependency: 1.83.x in `@clickhouse/loom` 1.3.0 through 1.4.2, and 1.83.x or 1.91.x in later
releases. Its dependencies need Node 22.22 or later. Install with
`npm install @clickhouse/loom@1.5.0 '@mastra/core@>=1.83.0 <1.84.0'`.

```ts
import { Agent as MastraAgent } from "@mastra/core/agent";
import { loomTools } from "@clickhouse/loom/integrations/mastra";

const assistant = new MastraAgent({
  id: "assistant",
  name: "assistant",
  instructions: "Recall what you know about the user before answering.",
  model,
  tools: loomTools(agent, { userId: "alice" }),
});
```

`LoomMemoryStorage` implements the native `MemoryStorage` domain. It keeps mutable
threads, complete message payloads and resource working memory in Loom through the SDK.
For native storage, also run `npm install --save-exact @mastra/memory@1.41.2`.

For automatic native memory, the app supplies `conversationCapture`, a `SessionCapture`
restored for the complete logical conversation family:

```ts
import { MastraCompositeStore } from "@mastra/core/storage";
import { Memory } from "@mastra/memory";
import { LoomMemoryStorage } from "@clickhouse/loom/integrations/mastra";

const memory = new Memory({
  storage: new MastraCompositeStore({
    id: "loom",
    domains: {
      memory: new LoomMemoryStorage(agent, {
        resourceId: "alice",
        storeId: "assistant",
        capture: conversationCapture,
      }),
    },
  }),
  options: {
    semanticRecall: false,
    observationalMemory: false,
    workingMemory: { enabled: true, scope: "resource" },
  },
});
```

Construct one storage and `Memory` instance per authenticated end-user. The canonical
`resourceId` is the actual Loom `user_id` on every thread, message and resource row, so
[user erasure](../memory/retention-and-erasure.md) covers them together. Reads without a
resource argument remain scoped to that bound user. Cross-resource writes are refused;
cross-resource reads return missing or empty results. Keep the same Loom agent and
`storeId` across processes to resume the same data. A store must not be shared across
users, and resource reassignment is unsupported.

With `capture`, construct a separate storage and `Memory` instance for each complete
conversation family. Keep its durable protection state across reconnects and restarts;
resource, store and thread IDs identify rows and do not restore protection authority.
The adapter retains the supplied capture and the client's contributing families before
asynchronous work. A marked recall returns only after every contributing family commits
protection. Later automatic callbacks raise `AutomaticCaptureSuppressed`, including
batch continuation, conditional-update retries and pending thread timestamp updates.
A marked write also refuses the callback, so a failed batch can leave earlier writes
stored. The refusal propagates through native `Memory` methods.

Omit `capture` only for explicitly owned CRUD. Those calls retain response observers
without becoming automatic. Model-selected `loomTools` calls remain explicit. The
adapter does not supply durable protection storage or create a conversation family.

Native listing supports thread/resource filters, date and metadata filters, ordering,
pagination and included message context across that user's threads. Lists scan the
store's scoped rows and retrieve full values by key before filtering; large histories
cost multiple HTTP calls. Partial updates use Loom's hash precondition and retry a
conflict up to three times. A missing resource is created with
`memory.set.if_match_sha256="absent"`; this requires a server that supports the absence
precondition. Older servers return `PRECONDITION_FAILED` instead of creating it, and the
adapter never retries unconditionally. Concurrent partial resource patches preserve
omitted working memory and merge metadata; whole-resource saves remain replacements.
Writes clear the default expiry. Server retention policies, explicit deletion, user
erasure and server policy refusals still apply.

Deletes use `memory.delete_version` with the exact identity and lossless version from
the validated read. A missing row is a no-op; a concurrent rewrite is preserved and
returns an error. Thread deletion captures the parent before deleting its observed
messages and still removes own orphan messages when that parent is missing. Deletes are
logical Loom tombstones; later explicit saves can recreate an entity. Batches, thread
timestamp updates and cascading deletes are separate operations: a failure can leave
partial work and is returned to the caller. A cascade cannot prevent a new message
after enumeration. The adapter provides no transaction, local fallback or additional
storage.

Semantic recall, observational memory, run fencing, atomic working-memory merges and
thread cloning are unsupported. Other storage domains are absent. The existing tools
remain available alongside native history and working memory. Mastra checks
each call against Loom's schema first and answers one outside it (a missing argument, an
extra key, a `top_k` above 20, a quoted number) with its own validation message; a call
within the schema that Loom refuses, or a server error, reaches the model as Mastra's
failed tool result with Loom's message. Either way the model reads the message and the run
goes on.

`make test-sdk-mastra-memory` runs the native tests with a fake Loom SDK transport.
`make test-sdk-mastra-memory-live` uses `LOOM_BASE_URL` and `LOOM_API_KEY`, with optional
`LOOM_ORG` and `LOOM_NAMESPACE`, to run the native memory lifecycle on a test deployment.
`make test-sdk-stores-live` takes the same variables, with a token that administers the
namespace, and checks that the TypeScript stores read back their own rows marked at each
`automaticPerItem` setting.

## AI SDK

`loomTools(agent, scope)` returns Loom's agent verbs as an AI SDK `ToolSet`, the record
`generateText`, `streamText` and the SDK's agents take as `tools`: the same `AgentTools` as
the [OpenAI Agents SDK](#openai-agents-sdk) adapter. `ai` 7.x is an optional peer
dependency (the package is ESM-only). Install with
`npm install @clickhouse/loom@1.5.0 'ai@>=7.0.0 <8.0.0'`.

```ts
import { generateText, stepCountIs } from "ai";
import { loomTools } from "@clickhouse/loom/integrations/ai-sdk";

const { text } = await generateText({
  model,
  tools: loomTools(agent, { userId: "alice" }),
  stopWhen: stepCountIs(5),
  prompt: "Book my usual seat to Lisbon",
});
```

The AI SDK has no memory store of its own: the messages of a conversation are the
caller's, and the tools give the model Loom's long-term memory. The AI SDK passes the
model's arguments through unchecked, and Loom checks them: it reads a quoted number as a
number and ignores an extra key. A call Loom refuses reaches the model as the AI SDK's
tool-error result with Loom's message, and the run goes on.

## n8n

The `@clickhouse/n8n-nodes-loom` community package gives self-hosted n8n a Loom Chat
Memory sub-node for its AI Agent and a Loom action node for Remember, Recall and Search
Knowledge. The action node can also connect as an agent tool. Both call your Loom
server through the SDK; data stays in your Loom deployment.

Install the package through n8n's Community Nodes settings after it is published, or
build a tarball from [`integrations/n8n`](https://github.com/ClickHouse/loom/tree/main/integrations/n8n)
and install it into the community nodes directory. Its README gives the checked build
and installation commands. The package bundles its SDK and framework libraries and is
not verified for n8n Cloud.

Create a Loom API credential with the server URL and a namespace-scoped writer token.
Set Organization, Namespace, Agent Name and User ID on each node. Connect Loom Chat
Memory to the AI Agent's Memory input and set Session ID to the conversation identifier
(such as the Chat Trigger's session ID). The workflow, user and session identify the
history. Context Window Length limits the interactions sent to the agent; older messages
stay in Loom until cleared. The history's reads are
[automatic reads](#stores-sessions-and-chat-memories) that send Per-Item Content (Own
Only, the default; None; All Readable), and a turn drawn from per-item content comes
back under All Readable, and under Own Only when the history's token saved it. Remember
stores durable facts separately from conversation history. Use separate namespaces and
restricted tokens for mutually untrusted users.

Without a community package, n8n's MCP Client Tool node can connect to Loom's MCP URL
with `?toolset=core` and a bearer token, and expose `loom_memory_set` and `loom_search`
to its AI Agent.
[The MCP client setup](./mcp-clients.md#other-editors-and-agents) describes that route.

## Dify

The Loom tools plugin runs Remember, Recall and Search knowledge as native Dify
tools. Install it from [Dify Marketplace](https://marketplace.dify.ai/plugin/clickhouse/loom)
or use the [local package instructions](../../../integrations/dify/README.md).
Configure a reachable Loom URL, a scoped writer token and the deployment's
organization, namespace and agent. Bind the User ID form field to your app's user;
it is separate from model-generated arguments.

Remember stores a fact, Recall searches that user's memories across agents, and
Search knowledge searches shared app documents. Both searches stay in the configured
namespace. The plugin calls the Python SDK, adds no store and keeps data in your Loom
deployment. [Privacy](../../../integrations/dify/PRIVACY.md) describes credentials,
network access, provider processing and retention. The hosted application test
exercises native tool workflows in Dify Community Edition. It does not test
Marketplace installation or Dify Cloud.

The [MCP/OpenAPI setup](mcp-clients.md#hosted-builders-and-chat-apps) also works without
the package.

## LangGraph

A store retains application-owned constructor and callback conversation contributors
across client rebinding. Bind complete contributor authority before construction and
use one store per logical conversation family; restore that family's existing capsule.
An existing automatic SDK context makes only that invocation automatic, with every
retained family checked before dispatch. Direct calls and model-selected tools remain
explicit, including after an automatic invocation ends. All calls retain response
observation, so a marked or malformed reply protects earlier contributors before
returning or refusing. Namespace, thread and user ids supply no protection authority.

Install the Python SDK and LangGraph to use `LoomStore` as a native `BaseStore`:

```bash
pip install clickhouse-loom langgraph
```

In this example, `builder` is the application's `StateGraph`, `input_state` is the
state to pass to the graph, and `protection` is the application's `SessionProtection`
for this conversation. Use a stable non-empty `user_id` without `/` or `.`, such as a
UUID string. Pass the store to `compile` so nodes can reach it through `get_store()`.

```python
from loom import Agent
from loom.integrations.langgraph import LoomStore

loom_agent = Agent(
    org="acme", namespace="support", agent="assistant", session_protection=protection
)
store = LoomStore(loom_agent)
try:
    graph = builder.compile(store=store)
    store.put(("users", user_id), "prefs", {"seat": "aisle"})
    matches = store.search(("users", user_id), query="seating preference", limit=3)
    result = graph.invoke(input_state, config={"max_concurrency": 1})
finally:
    store.close()
```

Use one store either through the sync methods or through the `a*` methods. Serialize
sync calls that share a store: they use the same event loop, which `store.close()`
closes with the agent. For parallel store calls, run the graph with `ainvoke`, use
`aput` and `asearch` in its async nodes, and finish with `await loom_agent.close()`.

| LangGraph                                    | Loom                                                                                                                           |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| namespace `("users", "alice")` + key `prefs` | memory key `lg/users/alice/prefs`, tags `lg:users` and `lg:users/alice` (one per prefix, so a prefix search is one tag filter) |
| `put(value)`                                 | `memory.set` with `wait_for_verdict`, so a search right after it finds the item; the JSON object is the memory's value         |
| `put(..., index=False)`                      | `memory_type="episodic"`: kept, not ranked                                                                                     |
| `put(..., ttl=minutes)`                      | `ttl_seconds`                                                                                                                  |
| `search(query=…)`                            | `memory.search`, then one `memory.bulk_get` for the values; `SearchItem.score` is the similarity                               |
| `search()` without a query                   | `memory.list`, by recency                                                                                                      |
| `filter`                                     | applied to the stored value with LangGraph's operators (`$eq $ne $gt $gte $lt $lte`)                                           |
| `list_namespaces`                            | derived from the keys under `lg/`                                                                                              |

`put` waits for the verdict on its write. A value that says what another semantic
memory in the agent's namespace already says, with case and punctuation ignored, can
be judged a merge
([how a write is judged](../memory/conflicts-and-refusal.md#how-a-write-is-judged)):
Loom then stores no row for the new key, so a `get` of that key returns nothing and
the earlier memory keeps the value. Under a run, the same match with a memory of
another run or of no run is judged a duplicate instead: the row is stored, as a
duplicate of it. A `put(..., index=False)` is compared with no memory.

`LoomStore(agent, tags=[...], search_top_k_cap=50)` also stamps extra tags on every
write and caps the rows one ranked search asks for. A ranked search ranks the bound
agent's memories in the agent's namespace, the rows `memory.bulk_get` then reads.

**Limits.** A ranked search asks for at most `search_top_k_cap` (50) rows, so
`offset + limit` past 50 returns fewer items. A search without a query and
`list_namespaces` page through `memory.list`; `filter` applies to each page. Without
`langgraph` installed, the module still imports (structural twins of `Item`,
`SearchItem` and the op types).

## LangGraph.js

This example needs `@clickhouse/loom` 1.4.1 or later, which exports
`@clickhouse/loom/integrations/langgraph`.

`LoomStore` extends `BaseStore` from `@langchain/langgraph-checkpoint`, an optional
peer dependency (1.2.3 or later in the 1.x line). Install it next to the SDK, and
`@langchain/langgraph` to compile a graph.
Keys and tags use the layout of the [Python store](#langgraph), so a Python graph and a
TypeScript graph using the same Loom org, namespace and agent can read each other's items.

```ts
import { Annotation, END, START, StateGraph } from "@langchain/langgraph";
import { Datapack } from "@clickhouse/loom";
import { LoomStore } from "@clickhouse/loom/integrations/langgraph";

const agent = new Datapack("acme", "support", { baseUrl, apiKey }).agent("assistant");
const State = Annotation.Root({ seat: Annotation<string> });
const graph = new StateGraph(State)
  .addNode("prefs", async (state, config) => {
    const saved = await config.store?.get(["users", "alice"], "prefs");
    if (typeof saved?.value.seat === "string") return { seat: saved.value.seat };
    await config.store?.put(["users", "alice"], "prefs", { seat: state.seat });
    return {};
  })
  .addEdge(START, "prefs")
  .addEdge("prefs", END)
  .compile({ store: new LoomStore(agent, { tags: ["support"] }) });

await graph.invoke({ seat: "aisle" });

// Outside a graph, a direct batch keeps `index` and `ttl`.
const store = new LoomStore(agent);
await store.batch([
  { namespace: ["users", "alice"], key: "prefs", value: { seat: "aisle" }, index: false, ttl: 30 },
]);
const namespaces = await store.listNamespaces({ prefix: ["users"] });
```

`LoomStore(agent, { tags?, searchTopKCap?, capture? })` takes extra tags for every write,
the ranked-search cap and an optional `SessionCapture`.

- **`index` and `ttl`.** In `@langchain/langgraph-checkpoint` 1.2.3 the store wrapper that
  a compiled graph hands to its nodes drops `index`, and the standard `put()` has no TTL
  field. A put from a graph node writes semantic memory without an explicit TTL. A direct
  `store.batch()` put keeps both: `index: false` writes an episodic memory, and `ttl`, in
  minutes, becomes `ttl_seconds`.
- **Merges.** As in the [Python store](#langgraph), a put waits for the verdict on its
  write: a value that says what another semantic memory already says can be judged a
  merge, and Loom then stores no row for the new key, so a `get` of that key returns
  `null`. A put with `index: false` is compared with no memory.
- **`listNamespaces`.** The wrapper inherits the upstream method, which throws, so a graph
  node cannot list namespaces. Called on `LoomStore` itself it works, and it accepts
  prefixes that contain `.` or `:`.
- **Namespaces.** A write needs a nonempty namespace. Python also stores items with an
  empty namespace, which a TypeScript store reads by exact key but leaves out of search
  and namespace listing.
- **Search.** A search with a `query` ranks the bound agent's memories and fetches their
  values under the same agent. It asks for at most 50 candidates by default, or
  `searchTopKCap` (1 to 500) when set. A search without a query lists by recency.
  Searches and namespace listing omit expired items.
- **Filters.** The operators are `$eq`, `$ne`, `$gt`, `$gte`, `$lt` and `$lte`, and a plain
  value means equality. Comparisons follow JSON types: `$gt` and the other ordering
  operators compare two numbers or two strings, and a boolean never equals a number.
- **Session protection.** `capture` is an app-owned `SessionCapture`. With it the store's
  calls are automatic, and each checks the family's protection after the reply. Without it
  the calls are explicit and only observe replies. The opening of the
  [LangGraph](#langgraph) section covers how contributors are retained.

## Strands Agents

`LoomMemoryStore` implements the `MemoryStore` protocol (`add` / `search`) that the
Strands Memory Manager uses to recall memories on fresh user turns by default. The
adapters can import without Strands, but these examples use its Memory Manager. Pass
your configured Strands `model` to the agent.

For Python, install both SDKs:

```sh
pip install 'clickhouse-loom==1.5.0' 'strands-agents==1.68.0'
```

```python
from loom import Agent
from loom.integrations.strands import LoomMemoryStore
from strands import Agent as StrandsAgent
from strands.memory import MemoryManager

async with Agent(org="acme", namespace="support", agent="assistant") as loom_agent:
    store = LoomMemoryStore(loom_agent, tags=["customer"])
    agent = StrandsAgent(
        model=model,
        memory_manager=MemoryManager(stores=[store], add_tool_config=True),
    )
    await agent.invoke_async("Which seat should I pick for my trip?")
```

For TypeScript, use Node.js 22.13.0 or later and install both SDKs:

```sh
npm install @clickhouse/loom@1.5.0 @strands-agents/sdk@1.27.0
```

```ts
import { Datapack } from "@clickhouse/loom";
import { LoomMemoryStore } from "@clickhouse/loom/integrations/strands";
import { Agent as StrandsAgent, MemoryManager } from "@strands-agents/sdk";

const loomAgent = new Datapack("acme", "support", { baseUrl, apiKey }).agent("assistant");
const store = new LoomMemoryStore(loomAgent, { tags: ["customer"] });
const agent = new StrandsAgent({
  model,
  memoryManager: new MemoryManager({ stores: [store], addToolConfig: true }),
});
await agent.invoke("Which seat should I pick for my trip?");
```

- **`add`** writes `memory.set` under a content-addressed key,
  `<key_prefix>/<first 20 hex of sha256(content)>`, so the same fact added twice is one
  row and the server's supersession handles near-duplicates. Metadata values under `kind`,
  `source`, `topic` and `category` (strings up to 64 characters) become `key:value` tags.
- **`search`** runs `memory.search` over the agent's namespace, limited to the store's
  tags and memory type. When Loom **abstains** (no hit above its calibrated floor), the
  store returns nothing rather than a weak match, so the Memory Manager adds no context at
  all; a hit below the floor in a response that does not abstain is left out too. Each
  entry's `content` is the hit's stored excerpt (`content_excerpt`), not the whole text:
  for a fact the store added, the fact as a JSON string and then its key, as in
  `"Alice prefers aisle seats" (#strands/<digest>)`, with a long fact cut so that the
  excerpt holds at most 1,200 characters. Each entry's metadata carries `memory_key`,
  `memory_type`, `similarity`, `source` and `valid_at`.

| Option (Python / TypeScript)              | Default    | Effect                                                        |
| ----------------------------------------- | ---------- | ------------------------------------------------------------- |
| `memory_type` / `memoryType`              | `semantic` | the type every write carries and every search is limited to   |
| `tags`                                    | none       | stamped on every write; searches require them                 |
| `max_search_results` / `maxSearchResults` | 3          | results per search when the caller does not say               |
| `honour_abstain` / `honourAbstain`        | `true`     | leave out hits below Loom's floor; nothing when Loom abstains |
| `key_prefix` / `keyPrefix`                | `strands`  | key prefix                                                    |
| — / `scope`                               | none       | TypeScript only: a per-store user, session or run scope       |

## Pipecat

`LoomMemoryService` owns two Pipecat `FrameProcessor`s that share one Loom `Agent` and
user. The recall processor sits after the user context aggregator and before the LLM; the
capture processor sits after the assistant aggregator. On a committed `LLMContextFrame`,
the recall processor searches Loom with the latest user message's text and inserts the
matches into the shared `LLMContext`. Audio and speculative context frames pass through
without recall. Another context frame carrying the same committed user message does not
repeat the search; a new message with identical text does. After the turn, the capture
processor sends the turn's user and assistant text to `memory.set_from_messages` when it
sees the assistant aggregator's `LLMContextAssistantTurnFrame`.

Pass the application's existing `SessionProtection` as `session_protection` when creating
the Loom agent. The example assumes the application supplies it as `protection`.

```python
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from loom import Agent
from loom.integrations.pipecat import LoomMemoryService

async with Agent(org="acme", namespace="support", session_protection=protection) as loom_agent:
    memory = LoomMemoryService(loom_agent, user_id="alice")
    context = LLMContext([{"role": "system", "content": "Be helpful."}])
    user, assistant = LLMContextAggregatorPair(context)
    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            user,
            memory.recall_processor(),
            llm,
            tts,
            transport.output(),
            assistant,
            memory.capture_processor(),
        ]
    )
```

Install with `pip install 'clickhouse-loom[pipecat]==1.5.0'`. In `clickhouse-loom` 1.3.0
through 1.4.2 the extra installs `pipecat-ai` 1.16.x; later releases allow 1.16.x or 1.19.x.
The package [`pipecat-clickhouse-loom`](../../../integrations/pipecat-clickhouse-loom/README.md)
publishes this same adapter for a Pipecat community listing. It imports
`loom.integrations.pipecat` and adds no second implementation.

The [text-only example](https://github.com/ClickHouse/loom/blob/main/sdk/python/examples/pipecat_text_memory.py)
uses a canned reply and requires the application's existing trusted session pointer.

| Pipecat                        | Loom                                                                                                                                                                                         |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LLMContextFrame` (recall)     | `memory.search` with the turn's latest user text; with `honour_abstain`, leaves out memories below Loom's floor and adds nothing when Loom abstains; the matches replace one developer block |
| `LLMContextAssistantTurnFrame` | the user text of the new turn and the assistant text of its response, sent to `memory.set_from_messages` (400 messages a call, the op's cap); memory blocks and empty text are not sent      |

Extraction runs under a Loom session derived from the user and the service's `session_id`
(`pipecat-` and a digest of the pair): Loom files a turn's verbatim chunks by session alone,
and a caller may choose its session ids. When `session_id` is omitted, the service mints one
for its lifetime, so the turns of one call share a session.

Use one service per logical conversation family. The service retains constructor and
callback contributors before native processing awaits, including committed context
frames whose capture happens later. Client rebinding cannot drop an earlier contributor.
Native user and session ids provide routing, not protection authority.

A first marked recall can enter the native context after durable protection. Later
automatic recall and capture are suppressed while native frames keep flowing. Protection
discards only the service's retry references and write tracking; it does not clear
application-owned history or acknowledge unsent extraction. These controls do not declare
fleet support or initialize a capsule during restore.

| `LoomMemoryService` argument | Default  | Effect                                                                                                                                                                                      |
| ---------------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `agent`                      | required | the `loom.Agent` the processors call; Pipecat awaits its processors, so a `SyncAgent` is refused                                                                                            |
| `user_id`                    | none     | the end user the memories belong to; unset, recall reads all namespace memories the token permits and extraction writes shared rows; empty, `-` or whitespace-padded ids raise `ValueError` |
| `session_id`                 | minted   | the caller's conversation id, folded into the Loom session; unset, a fresh id is used for this service instance                                                                             |
| `top_k`                      | 5        | memories per turn, from 1 to 500                                                                                                                                                            |
| `honour_abstain`             | `True`   | leave out memories below Loom's floor; nothing when Loom abstains                                                                                                                           |
| `defer`                      | `True`   | queue the extraction on the server instead of waiting                                                                                                                                       |

## Semantic Kernel

Semantic Kernel gives an agent tools through a kernel plugin. `loom_plugin` returns
ClickHouse Loom's memory verbs, document search and, with `code_namespace`, the code
index as a `KernelPlugin` named `Loom`. Install with
`pip install 'clickhouse-loom[semantic-kernel]'`.

Semantic Kernel's vector store keeps records the caller writes and searches them by a
vector the caller computed. ClickHouse Loom embeds on the server and answers memory,
documents and the code index through its own operations, so the adapter is the plugin
the agent calls as tools.

Configure the [Loom SDK connection](../../reference/python-sdk.md#construction) and
replace `acme` and `support` with your organization and namespace. `code_namespace` is
the namespace of the indexed repository. Await `recall_seat` with your configured chat
completion service and the authenticated user's ID. The example offers recall, document
search and the code index. It does not give the model a memory write tool.

```python
from semantic_kernel.agents import ChatCompletionAgent
from semantic_kernel.connectors.ai.chat_completion_client_base import (
    ChatCompletionClientBase,
)

from loom import Agent
from loom.integrations.semantic_kernel import loom_plugin


async def recall_seat(service: ChatCompletionClientBase, user_id: str) -> str:
    if not user_id or user_id in {"-", "*"} or user_id != user_id.strip():
        raise ValueError("Recall needs an authenticated user ID")

    async with Agent(org="acme", namespace="support") as loom_agent:
        plugin = loom_plugin(
            loom_agent,
            user_id=user_id,
            code_namespace="repo",
            only=["loom_recall", "loom_search_documents", "loom_code_lookup"],
        )
        assistant = ChatCompletionAgent(
            service=service,
            name="helper",
            instructions=(
                "Search memory and documents before answering, and look up "
                "indexed code before describing how it behaves."
            ),
            plugins=[plugin],
        )
        response = await assistant.get_response("Which seat do I usually choose?")
        return response.message.content
```

The plugin's functions are `loom_recall`, `loom_search_documents` and `loom_code_lookup`.
Semantic Kernel calls them by the fully qualified names `Loom-loom_recall`,
`Loom-loom_search_documents` and `Loom-loom_code_lookup`. The same plugin can be added
to a kernel with `kernel.add_plugin(plugin)` and invoked with
`await kernel.invoke(plugin["loom_recall"], query="seat preference")`.

`user_id`, `session_id` and `run_id` bind every call to one scope. `only=[...]` keeps a
subset. `max_result_chars` (8,000 by default) caps what a call returns. Omit
`code_namespace` when the agent does not need the code index. A `SyncAgent` is refused,
because the functions await the agent.

## Langflow

The [Loom Langflow component](../../../integrations/langflow/README.md) saves a memory,
searches memories, and searches knowledge documents from a Langflow flow. It is a
Langflow `Component` with typed inputs for the namespace, the user, and the query,
plus an action dropdown (`save`, `search memory`, `search documents`). Follow the
[extension wheel instructions](../../../integrations/langflow/README.md#build-an-extension-wheel)
to build from source for LFX 1.13.3 through 1.14.x on Python 3.11 through 3.14. To load the
component without the wheel, use the
[custom-component instructions](../../../integrations/langflow/README.md#load-the-custom-component)
for Langflow 1.13.3 through 1.14.x. The hosted package check tests installation and
discovery, not a live flow.

The component constructs a `SyncAgent` and calls `memory.set`, `memory.search`, or
`knowledge.search`; the user input is `user_id` on the memory write and search. A save
the server refuses because the token read nothing in Loom and the save declares nothing
(422 `derivation_required`) goes once more with `labels: []`, the flow's text being from
outside Loom.
Knowledge search is namespace-scoped. Data stays in your Loom deployment; the
component adds no store.

## Agent orchestrators

A harness that runs several agents gives them shared, durable memory by mounting Loom's
MCP endpoint in each:

```yaml
mcp_servers:
  loom:
    type: streamable-http # some clients call it `http`
    url: ${LOOM_BASE_URL}/mcp
    headers:
      Authorization: Bearer ${LOOM_API_KEY}
```

- Agents in one namespace share everything. A sub-agent that should read a team
  namespace but write only its own gets a `viewer` grant on the team namespace
  ([tokens and grants](../../guides/tokens-and-grants.md)).
- Checkpoint task state with `working_memory.*` under a `run_id`; the next agent reloads
  it through `context.pack` ([trace and resume](../../guides/trace-and-resume.md)).
- Hand work between agents with the [task inbox](../tasks-and-decisions.md#task-inbox).

With the TypeScript SDK, `agentId` in a call's `Scope` overrides the agent name, so one
client can speak for several agents.

## Failure modes

- **Abstain is not an error.** An empty search means nothing cleared Loom's floor.
- **CrewAI carries on without memory when a memory call fails.** A crew runs the task
  anyway: a failed save prints only for a `verbose` agent, and a failed recall shows only as
  a `MemoryRetrievalFailedEvent` on CrewAI's event bus, so an unreachable Loom is otherwise
  silent. A call of `loom_search_documents`, `loom_search_code` or `loom_save_memory` that
  Loom refuses returns the error as the tool result, and the crew goes on.
- **An AG2 turn fails when Loom is unreachable.** `LoomRecallPolicy` runs before each
  model call of the turn, and `AssemblerMiddleware` does not catch a policy's error.
- **An Agent Framework run fails when Loom is unreachable.** The `Agent` does not catch a
  provider's error, before the run or after it. A failure after the run comes once the model
  has answered: the run raises, a history provider that runs after Loom's (the agent's
  in-memory one) does not record the turn, any tool's effect stays, and a streamed reply has
  already been shown.
- **ADK carries on without memory when `preload_memory`'s search fails.** It logs a
  warning and the model call goes on; a failed `load_memory` search or save callback fails
  the run.
- **An AutoGen turn fails when Loom is unreachable.** `AssistantAgent` calls
  `update_context` once per turn, before its first model call, and does not catch its
  errors.
- **A refused tool call reaches the model, and the run goes on.** The stock `loom_tools`
  and `loomTools` adapters for the OpenAI Agents SDK return Loom's error as the call's result.
  The custom Python recall example uses the SDK's default generic tool error. The Pydantic AI,
  Mastra and AI SDK tools return Loom's error as a failed tool result (Mastra answers a call
  outside Loom's schema with its own validation message first), and the AG2 tools as a tool error.
- **Write verdicts are hidden by the framework interface.** A `put` or `add` that lands as
  `conflicted` or `duplicate` returns normally; read the namespace's conflicts in the
  dashboard or with `conflicts.list` ([conflicts and refusal](../memory/conflicts-and-refusal.md)).
- **One store per event loop** for LangGraph's sync API: mixing sync and async calls on
  one store runs the agent on two loops.
- **A Pipecat turn continues when Loom is unreachable.** The recall and capture processors
  still push the frame they were given: the context frame reaches the model, and audio
  frames stay on their path. A failed capture leaves the turn in the conversation but not
  in Loom.

## Related

- [Python SDK](../../reference/python-sdk.md) and [TypeScript SDK](../../reference/typescript-sdk.md).
- [Writing memory](../memory/writing.md) and [search and ask](../memory/search-and-ask.md).
- [Integrations overview](./index.md).

- [Context-provider architecture](../../architecture/agent-framework-adapter.md).
- [Memory-tool architecture](../../architecture/claude-memory-adapter.md).
- [Session history architecture](../../architecture/openai-agents-sessions.md).
- [ADK adapter architecture](../../architecture/google-adk-adapter.md).
