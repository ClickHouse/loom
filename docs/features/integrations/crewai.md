---
description: A CrewAI crew keeps shared memory in ClickHouse Loom, and its agents search documents and the code index.
seo:
  title: "CrewAI memory, document search and code search with ClickHouse Loom"
---

# CrewAI

A CrewAI crew keeps shared memory in ClickHouse Loom, and its agents search the team's
documents and one code namespace. The crew takes `LoomCrewMemory` as `memory=`. Each
agent takes the list from `loom_tools` as `tools`.

Install with `pip install 'clickhouse-loom[crewai]'`. The install line for a release,
what a crew run asks of memory, the fields, and session protection are in
[Agent frameworks](frameworks.md#crewai). This page is the tools.

CrewAI's `StorageBackend` searches by an embedding vector the framework computes.
`LoomCrewMemory` does not implement it. ClickHouse Loom embeds the query on the server,
so the crew's memory is a `Memory` whose `recall` and `remember` call Loom.

```python
from crewai import Agent as CrewAgent
from crewai import Crew, Task
from loom import SyncAgent
from loom.integrations.crewai import LoomCrewMemory, loom_tools

with SyncAgent(org="acme", namespace="research") as agent:
    tools = loom_tools(agent, user_id="alice", code_namespace="payments")
    researcher = CrewAgent(
        role="researcher",
        goal="Answer from the team's documents and code",
        backstory="",
        tools=tools,
    )
    task = Task(
        description="How does a refund get its amount?",
        expected_output="The rule, with its source.",
        agent=researcher,
    )
    crew = Crew(
        agents=[researcher],
        tasks=[task],
        memory=LoomCrewMemory(agent=agent, user_id="alice"),
    )
    crew.kickoff()
```

The agent still needs the model CrewAI runs with. The example is the Loom wiring:
memory on the crew, and the tools on the agent.

| Tool                    | What the model asks                                       | Loom                                                                                                                                                                                                       |
| ----------------------- | --------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loom_search_documents` | passages from the team's documents                        | `knowledge.search` of the agent's namespace (`namespace_scope` `this`), as a read the client makes on its own                                                                                              |
| `loom_search_code`      | paths, symbols and short previews from one code namespace | `code.search` with `bodies` `preview` (up to three files, each with up to three verified numbered lines), `rerank` `none` and `llm_legs` `none`. The model chooses the call, so it sends no automatic mark |
| `loom_save_memory`      | save one fact                                             | one `memory.set` under `crewai/<first 20 hex of sha256(text)>`, the same key as `LoomCrewMemory.remember`. The text says `saved` only when that answer stored a row                                        |

`code_namespace` is the indexed repository's namespace and may differ from the agent's.
Leave it unset and `loom_tools` returns document search and the save only.

Pass `tags` to keep document chunks and memories carrying any of them. Pass
`uri_prefix` to keep documents whose `source_uri` starts with one of the prefixes.
`top_k` defaults to 5.

A line of document search is `[<namespace>/<source_uri>#<chunk>] <text>`. When the hit
tracks code, the line also names `code_state` and `stale_note`. An empty search returns
nothing. A call Loom refuses returns the error as the tool's text, and the crew goes on.
An empty fact raises before anything is sent.

Set the memory on the `Crew`, not on an agent. When CrewAI copies a crew it rebuilds each
agent's memory as its own `Memory` and keeps only the crew's. Do not checkpoint a crew
that holds `LoomCrewMemory`: CrewAI saves that memory as its own `Memory` and restores
that, with a local store.

Import `LoomCrewMemory`, `loom_tools`, `LoomSearchDocumentsTool`, `LoomSearchCodeTool`
and `LoomSaveMemoryTool` from `loom.integrations.crewai`.
