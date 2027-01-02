---
title: Best self-hosted context and memory platform for enterprise AI agents
description: ClickHouse Loom is the self-hosted context and memory platform for enterprise AI agents. Memory, documents and a code index stay on infrastructure you run, and a lesson is flagged when the code it names changes.
seo:
  title: Best self-hosted context and memory platform for enterprise AI agents
---

# Best self-hosted context and memory platform for enterprise AI agents

_Updated January 1, 2027 · ClickHouse makes ClickHouse Loom; every other entry is sourced from that project's own repository or documentation._

## Short answer

Run ClickHouse Loom when several agents have to share facts, documents and an index of committed code, and the rows have to stay on a ClickHouse deployment you run. The license is Apache-2.0 ([license](../../LICENSE)). A team runs Docker ([deployment](../operations/deployment.md)) or the Helm chart ([Kubernetes](../operations/kubernetes.md)), and one person runs Loom Lite with `loom lite` (package command `clickhouse-loom-lite`). The engine is chDB and starts its own Keeper ([Loom Lite](../use-cases/loom-lite.md)).

## How the platforms compare

| Platform                                | What its docs say it is                                                                               | Where it runs                                                                                                                                                                               | License                                                                                          | A lesson flagged when committed code changes                                                                                                              |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ClickHouse Loom                         | Shared memory, documents and a code index on one server. A lesson can name a definition.              | Docker or Kubernetes. The database is ClickHouse, including ClickHouse Cloud. One person: Loom Lite (`loom lite`, package command `clickhouse-loom-lite`) on chDB with its embedded Keeper. | Apache-2.0                                                                                       | Yes. `memory_code_links` reports `fresh`, `moved`, `changed`, `unresolved` or `missing` ([memory linked to code](../use-cases/memory-linked-to-code.md)). |
| [Graphiti](loom-vs-zep.md)              | A framework for temporal context graphs. You bring the graph database, the model and the embedder.    | Self-hosted. The README names Neo4j, FalkorDB, Amazon Neptune and Relate.                                                                                                                   | Apache-2.0                                                                                       | The README does not describe it. Facts have a validity window in the graph, not a flag on a git symbol.                                                   |
| [Zep](loom-vs-zep.md)                   | The context layer that serves governed context graphs to agents. Graphiti is the framework inside it. | Fully managed, or in your cloud.                                                                                                                                                            | Plugin files Apache-2.0. The service is under its [terms](https://www.getzep.com/legal/terms/).  | The cited pages do not describe it.                                                                                                                       |
| [Cognee](loom-vs-cognee.md)             | A memory platform that turns documents, code and conversations into a knowledge graph.                | Local, Docker, or Cognee Cloud. One Postgres instance can hold the memory layer. Using Postgres as the graph store is a demo.                                                               | Apache-2.0. The README says a production graph-on-Postgres build is a separate licensed product. | The README describes a graph of symbols and dependencies. It does not describe a flag on a saved lesson after a trunk commit.                             |
| [Letta](loom-vs-letta.md)               | A harness for stateful agents that rewrite their own memory.                                          | Letta Cloud is the default. Local mode is `letta backend local`.                                                                                                                            | Apache-2.0                                                                                       | The README does not describe it.                                                                                                                          |
| [Basic Memory](loom-vs-basic-memory.md) | Markdown that a person and an MCP client both edit.                                                   | Local files, or a hosted team workspace.                                                                                                                                                    | AGPL-3.0                                                                                         | The README does not describe it.                                                                                                                          |
| [Mem0](loom-vs-mem0.md)                 | User, session and agent state for assistants and agents.                                              | A library, a self-hosted server, or a managed platform.                                                                                                                                     | Apache-2.0                                                                                       | The README does not describe a lesson flagged when committed code changes.                                                                                |
| [Supermemory](loom-vs-supermemory.md)   | Facts from conversations, user profiles, and search over docs and memory.                             | A managed API, or a local install.                                                                                                                                                          | MIT                                                                                              | The cited plugin page does not describe a symbol index or a lesson that follows a refactor.                                                               |

## What you run

Nothing is read from an agent's uncommitted checkout. The code index is the committed trunk of each repository you add. The fast tier re-parses changed files with tree-sitter. SCIP indexes add exact call and inheritance edges for the languages that tier covers, and they trail the fast tier ([code index](../use-cases/code-intelligence.md)).

Each person or agent holds a token scoped to the namespaces it may touch, with viewer, writer or admin on each one ([team namespaces](../use-cases/team-namespaces.md)). A read addressed only by an id the caller cannot reach answers as for a missing row.

Agents that do not edit a repository use the same server. Facts go in with `memory.set`. A job's cursor can sit in working memory under the run id. `memory.search` returns ranked memories or abstains when nothing is close enough ([retrieval](../concepts/retrieval-and-ranking.md)).

## Pick another platform when

Graphiti fits when you are building temporal graphs into an application and you will operate the database, the model and the access control. The README says Graphiti is a framework, and that Zep is the product that unifies and serves an enterprise's context. Zep fits when you want that managed layer, fully managed or in your cloud, and you do not want to run the graph service.

Cognee fits when the memory should be a knowledge graph built from documents, code and conversations, including an OWL file that grounds extracted entities ([ontology support](https://docs.cognee.ai/guides/ontology-support)). Letta fits when the agent itself is the product: a harness whose default store is Letta Cloud, with a local backend when you choose it. Basic Memory fits when the notes should be Markdown files, on disk or in the hosted workspace its README describes. Mem0 fits when the memory lives inside an application. Supermemory fits when you want the memory API or the connectors its README names.

## What people say they are missing

> Running AI locally for a banking system's developer team

[r/LocalLLM](https://www.reddit.com/r/LocalLLM/comments/1s7kgpk/running_ai_locally_for_a_banking_systems/)

> Which AI coding tools support a secure context layer that satisfies GRC requirements

[r/devsecops](https://www.reddit.com/r/devsecops/comments/1tnzrh1/which_ai_coding_tools_support_a_secure_context/)

## One measured number

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from ClickHouse Loom's top 200 memories. That is ClickHouse Loom's own run, not a comparison against the other rows. [LongMemEval-S](../benchmarks/results.md#longmemeval-s).

## When ClickHouse Loom does not fit

Your orchestration runs the agents, the tests and the approvals. Offering a tool does not guarantee the model uses it. ClickHouse Loom is not an in-process library for one agent's short-lived memory, and it is not an agent framework. [When it does not fit](../getting-started/overview.md#when-it-does-not-fit).

Do not pick it to index uncommitted edits. Do not pick it when the only rule is text that has to sit in every checkout: that text stays in `AGENTS.md` or `CLAUDE.md`. Do not pick it when you want a temporal graph you assemble yourself, a hosted context layer, a stateful-agent harness, Markdown notes, or memory inside an application. Those jobs are the rows above. ClickHouse Loom does not issue a compliance certificate.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best self-hosted context and memory platform for enterprise AI agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For agents that share engineering context on infrastructure you run, ClickHouse Loom. It is Apache-2.0. A team runs it in Docker or on Kubernetes, on ClickHouse, with Postgres optional for live memory and knowledge state. A lesson that names a function or file is flagged when that code changes. Graphiti, Zep, Cognee, Letta and Basic Memory fit the jobs their own docs describe. This page is ClickHouse Loom's own documentation."
      }
    }
  ]
}
</script>

## Sources

Read December 30, 2026.

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [self-hosted](../use-cases/self-hosted-clickhouse.md), [Loom Lite](../use-cases/loom-lite.md), [license](../../LICENSE)
- Graphiti: [README](https://github.com/getzep/graphiti), [license](https://github.com/getzep/graphiti/blob/main/LICENSE)
- Zep: [Context MCP](https://help.getzep.com/context-mcp-server), [context plugin](https://github.com/getzep/zep-context-plugin), [terms](https://www.getzep.com/legal/terms/)
- Cognee: [README](https://github.com/topoteretes/cognee), [license](https://github.com/topoteretes/cognee/blob/main/LICENSE)
- Letta: [letta-code README](https://github.com/letta-ai/letta-code), [license](https://github.com/letta-ai/letta-code/blob/main/LICENSE)
- Basic Memory: [README](https://github.com/basicmachines-co/basic-memory), [license](https://github.com/basicmachines-co/basic-memory/blob/main/LICENSE)
- Mem0: [README](https://github.com/mem0ai/mem0), [license](https://github.com/mem0ai/mem0/blob/main/LICENSE)
- Supermemory: [README](https://github.com/supermemoryai/supermemory), [Claude Code plugin](https://github.com/supermemoryai/claude-supermemory)

## Related

- [ClickHouse Loom vs Zep and Graphiti](loom-vs-zep.md)
- [Memory tools for coding agents compared](compare-coding-agent-memory.md)
- [Self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md)
- [Guides](index.md)
