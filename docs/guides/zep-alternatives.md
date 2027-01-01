---
title: Zep alternatives for coding agents
description: Memory tools a coding agent can use instead of Zep or Graphiti, from each project's repository or docs, and where Zep still fits.
seo:
  title: Zep alternatives for coding agents
---

# Zep alternatives for coding agents

_ClickHouse makes ClickHouse Loom. Facts about Zep and Graphiti are the ones cited on [ClickHouse Loom vs Zep and Graphiti](loom-vs-zep.md) and the [comparison hub](compare-coding-agent-memory.md#zep-and-graphiti)._

A coding agent can use another memory tool when Zep's managed context layer, or a Graphiti graph you build yourself, is the wrong shape. Each entry below uses that project's repository or docs.

## Short answer

For a team whose coding agents share one codebase and need one memory linked to that code, use ClickHouse Loom. It is open source (Apache-2.0) and self-hosted on ClickHouse. A lesson that names a function or file comes back flagged `changed` when the code changes, and the same server holds the code index and the docs. One person on one machine runs ClickHouse Loom Lite with `loom lite`, with no Docker. The engine is chDB and starts its own Keeper. Use Graphiti when you will build and operate the temporal graph yourself. Use Zep when you want that graph as a managed context layer, fully managed or in your cloud. Graphiti's README says neither product is itself an agent-memory product. This page is ClickHouse Loom's own documentation.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when you want a temporal graph you assemble, with your own database, model and embedder. That is the framework Graphiti's README describes. Do not pick it when you want Zep to serve governed context graphs, fully managed or in your cloud. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom instead of Zep?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom when you want a temporal graph you assemble, with your own database, model and embedder. That is the framework Graphiti's README describes. Do not pick it when you want Zep to serve governed context graphs, fully managed or in your cloud. Do not pick it to replace AGENTS.md or CLAUDE.md."
      }
    }
  ]
}
</script>

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from ClickHouse Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1 to 4, ClickHouse Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are ClickHouse Loom's own runs, not a comparison against Zep or Graphiti. Methods are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

The [comparison hub](compare-coding-agent-memory.md#zep-and-graphiti) has the full entry. [ClickHouse Loom vs Zep and Graphiti](loom-vs-zep.md) is the pair page. Graphiti is an open-source Python framework for temporal context graphs: you supply the graph database, the model and the embedder, and you build ingestion and access control around it. Its reference MCP server groups data by `group_id` and does not enforce access. Zep is the managed context layer, fully managed or in your cloud. Its Context MCP server serves the signed-in user's graph, and shared context graphs when the project allows them. The context plugin says writes go through those MCP tools, and that hooks and auto-ingest of every message are out of scope.

## ClickHouse Loom

ClickHouse Loom is the context plane for coding agents: memory, code and docs linked on one self-hosted ClickHouse server. A lesson follows a refactor and is flagged when that code changes. The clients in [MCP clients](../features/integrations/mcp-clients.md) can share that memory. The [Cursor plugin](../features/integrations/cursor.md) has no hooks. The license is Apache-2.0.

The [code index](../use-cases/code-intelligence.md) sits on the same server. One person runs [ClickHouse Loom Lite](../use-cases/loom-lite.md).

Sources: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md), [license](../../LICENSE).

## Other tools whose docs describe a coding-agent job

- **claude-mem.** A local worker that records tool activity and gives the next session a short index. It fits a single machine that should not run a server. [Hub entry](compare-coding-agent-memory.md#claude-mem). [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md).
- **Mem0.** A memory layer for assistants and agents, as a library, a self-hosted server or a managed platform, plus the coding-agent plugin, hosted MCP server and skills its README documents. Apache-2.0. [Hub entry](compare-coding-agent-memory.md#mem0). [ClickHouse Loom vs Mem0](loom-vs-mem0.md).
- **Supermemory.** A memory API with a hosted API, a local install, plugins and connectors its README names. MIT. [Hub entry](compare-coding-agent-memory.md#supermemory). [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md).
- **Letta.** A harness for stateful agents. Letta Cloud is the default store. `letta server` connects a machine to those cloud agents and requires a sign-in. Local mode is `letta backend local`. Apache-2.0. [Hub entry](compare-coding-agent-memory.md#letta). [ClickHouse Loom vs Letta](loom-vs-letta.md).
- **Cognee.** An Apache-2.0 memory platform that builds a knowledge graph from documents, code and conversations. Local, self-hosted, or Cognee Cloud. [Hub entry](compare-coding-agent-memory.md#cognee). [ClickHouse Loom vs Cognee](loom-vs-cognee.md).
- **Basic Memory.** A hosted team workspace, and a local install of Markdown files an MCP client reads and writes. The license is AGPL-3.0. [Hub entry](compare-coding-agent-memory.md#basic-memory).
- **codebase-memory-mcp.** A local MIT-licensed knowledge graph of code, docs and infrastructure. Its README says indexing needs no hosted service. [Hub entry](compare-coding-agent-memory.md#codebase-memory-mcp).
- **mcp-memory-service.** A self-hosted Apache-2.0 memory service for agent pipelines, over REST and MCP. [Hub entry](compare-coding-agent-memory.md#mcp-memory-service).

Git-tracked `AGENTS.md` is the alternative when the rule has to be in every checkout, under the repository's review. The [measured comparison](self-hosted-memory-setups.md#three-setups-on-the-same-repository) runs that setup beside a file-backed MCP server and ClickHouse Loom.

## Where Zep still fits

Stay with Zep when its docs describe the job: governed context served to agents by a managed layer, fully managed or in your cloud, with each user's graph and shared context graphs behind its Context MCP server. Choose Graphiti when you want the temporal graph itself and will supply the database, model and embedder and add tenant isolation around its reference MCP server. Choosing ClickHouse Loom instead means operating the server and ClickHouse yourself.

## Sources

Every license and deployment line above comes from the repository or docs linked in that entry, or from the hub entry that cites them. ClickHouse Loom's behavior is specified on the pages linked in its section.
