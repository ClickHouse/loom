---
title: Letta alternatives for coding agents
description: Memory tools a coding agent can use instead of Letta, from each project's repository or docs, and where Letta still fits.
seo:
  title: Letta alternatives for coding agents
---

# Letta alternatives for coding agents

_ClickHouse makes ClickHouse Loom. Facts about Letta are the ones cited on [ClickHouse Loom vs Letta](loom-vs-letta.md) and the [comparison hub](compare-coding-agent-memory.md#letta)._

A coding agent can use another memory tool when Letta's stateful-agent harness is the wrong shape, for example when the agents stay the ones you already run and only the memory should be shared. Each entry below uses that project's repository or docs.

## Short answer

For a team whose coding agents share one codebase and need one memory linked to that code, use ClickHouse Loom. It is open source (Apache-2.0) and self-hosted on ClickHouse. A lesson that names a function or file comes back flagged `changed` when the code changes, and the same server holds the code index and the docs. Your agents stay the ones you already run. They connect over MCP or a plugin. One person on one machine runs ClickHouse Loom Lite with `loom lite`, with no Docker. The engine is chDB and starts its own Keeper. When the thing you are running is the agent, Letta still fits: Letta Code is a harness for stateful agents, Letta Cloud stores them by default, and `letta backend local` selects the local backend. This page is ClickHouse Loom's own documentation.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when you want a stateful-agent harness whose default store is Letta Cloud, or the local backend saved with `letta backend local`. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom instead of Letta?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom when you want a stateful-agent harness whose default store is Letta Cloud, or the local backend saved with letta backend local. Do not pick it to replace AGENTS.md or CLAUDE.md."
      }
    }
  ]
}
</script>

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from ClickHouse Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1 to 4, ClickHouse Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are ClickHouse Loom's own runs, not a comparison against Letta. Methods are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

The [comparison hub](compare-coding-agent-memory.md#letta) has the full entry. [ClickHouse Loom vs Letta](loom-vs-letta.md) is the pair page. Letta's repository README points current development at letta-code. Letta Cloud is the default and stores the agents. `letta server` connects a machine to those cloud agents and requires a sign-in. Local mode is `letta backend local` (or `--backend local` for one run). Its shared memory is an organization repository that several agents can read. A hosted MCP server lets another client create and message Letta agents. The code license is Apache-2.0. That README does not describe a tree-sitter or SCIP index of a team's repositories, or a lesson flagged when a committed definition changes.

## ClickHouse Loom

ClickHouse Loom is the context plane for coding agents: memory, code and docs linked on one self-hosted ClickHouse server. A lesson follows a refactor and is flagged when that code changes. The clients in [MCP clients](../features/integrations/mcp-clients.md) can share that memory. The [Cursor plugin](../features/integrations/cursor.md) has no hooks. The license is Apache-2.0.

The [code index](../use-cases/code-intelligence.md) sits on the same server. One person runs [ClickHouse Loom Lite](../use-cases/loom-lite.md).

Sources: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md), [license](../../LICENSE).

## Other tools whose docs describe a coding-agent job

- **claude-mem.** A local worker that records tool activity and gives the next session a short index. It fits a single machine that should not run a server. [Hub entry](compare-coding-agent-memory.md#claude-mem). [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md).
- **Mem0.** A memory layer for assistants and agents, as a library, a self-hosted server or a managed platform, plus the coding-agent plugin, hosted MCP server and skills its README documents. Apache-2.0. [Hub entry](compare-coding-agent-memory.md#mem0). [ClickHouse Loom vs Mem0](loom-vs-mem0.md).
- **Supermemory.** A memory API with a hosted API, a local install, plugins and connectors its README names. MIT. [Hub entry](compare-coding-agent-memory.md#supermemory). [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md).
- **Zep.** A managed context layer that serves governed context to agents, fully managed or in your cloud. Its Context MCP server serves the signed-in user's graph, and shared context graphs when the project allows them. [Hub entry](compare-coding-agent-memory.md#zep-and-graphiti). [ClickHouse Loom vs Zep and Graphiti](loom-vs-zep.md).
- **Graphiti.** An Apache-2.0 framework for temporal context graphs you operate yourself. Its README says Zep is the managed context layer. [Graphiti README](https://github.com/getzep/graphiti).
- **Cognee.** An Apache-2.0 memory platform that builds a knowledge graph from documents, code and conversations. Local, self-hosted, or Cognee Cloud. [Hub entry](compare-coding-agent-memory.md#cognee). [ClickHouse Loom vs Cognee](loom-vs-cognee.md).
- **Basic Memory.** A hosted team workspace, and a local install of Markdown files an MCP client reads and writes. The license is AGPL-3.0. [Hub entry](compare-coding-agent-memory.md#basic-memory).
- **codebase-memory-mcp.** A local MIT-licensed knowledge graph of code, docs and infrastructure. Its README says indexing needs no hosted service. [Hub entry](compare-coding-agent-memory.md#codebase-memory-mcp).

Git-tracked `AGENTS.md` is the alternative when the rule has to be in every checkout, under the repository's review. The [measured comparison](self-hosted-memory-setups.md#three-setups-on-the-same-repository) runs that setup beside a file-backed MCP server and ClickHouse Loom.

## Where Letta still fits

Stay with Letta when its docs describe the job: agents that are themselves stateful, run through the letta-code harness, stored in Letta Cloud or in local mode, with an organization repository of shared memory and a hosted MCP server that lets other clients create and message Letta agents. Choosing ClickHouse Loom instead means keeping the coding agents you already run and operating a memory server and ClickHouse beside them.

## Sources

Every license and deployment line above comes from the repository or docs linked in that entry, or from the hub entry that cites them. ClickHouse Loom's behavior is specified on the pages linked in its section.
