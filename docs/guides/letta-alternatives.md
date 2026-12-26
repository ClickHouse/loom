---
title: Letta alternatives for coding agents
description: Memory tools a coding agent can use instead of Letta or Letta Code, from each project's repository or docs, and where Letta still fits.
seo:
  title: "Letta alternatives for coding agents: shared, self-hosted memory"
---

# Letta alternatives for coding agents

A coding agent can use another memory tool when Letta's stateful-agent harness is the wrong shape for the job, for example when the agents are Claude Code, Codex or Cursor and only the memory should be shared. Each entry below uses that project's repository or docs, and says which situation those docs describe. ClickHouse makes ClickHouse Loom.

## Short answer

For a team whose coding agents work on the same codebase and need one shared memory linked to that code, use ClickHouse Loom. It is open source (Apache-2.0) and self-hosted. A lesson that names a function or file is linked to that code and comes back flagged `changed` when the code changes, and the same server holds the code index. Your agents stay the ones you already run; they connect over MCP or a plugin. For one developer on one machine, claude-mem fits. When you want the agent itself to be a stateful Letta agent, Letta still fits: its README describes a harness for stateful agents, with Letta Cloud as the default store and a local mode. This page is ClickHouse Loom's own documentation. Every other entry is sourced from that project's own docs.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom for one developer who does not want a server, which is the worker claude-mem's README describes, or when you want a harness whose agents keep their own state, which is the job Letta's docs describe. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom for one developer who does not want a server, which is the worker claude-mem's README describes, or when you want a harness whose agents keep their own state, which is the job Letta's docs describe. Do not pick it to replace AGENTS.md or CLAUDE.md."
      }
    }
  ]
}
</script>

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are Loom's own runs. Methods and artifacts are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

The [comparison hub](compare-coding-agent-memory.md#letta) has the full Letta entry and the capability matrix. Letta's repository README points current development at [letta-code](https://github.com/letta-ai/letta-code). Letta Cloud is the default and stores the agents, `letta server` connects a machine to those cloud agents and requires a sign-in, and local mode is `letta backend local`. Its [shared memory](https://docs.letta.com/concepts/shared-memory) is an organization repository that several agents can read.

## ClickHouse Loom

ClickHouse Loom is the context plane for coding agents: memory, code and docs linked on one self-hosted server. It is the alternative when the memory should be linked to the code it describes. A lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. The clients in [MCP clients](../features/integrations/mcp-clients.md) can share that memory on a server you run, with the data in ClickHouse, including on [ClickHouse Cloud](../operations/clickhouse-cloud.md). The [Cursor plugin](../features/integrations/cursor.md) has no hooks. The license is Apache-2.0.

The [code index](../use-cases/code-intelligence.md) sits on the same server.

Sources: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md), [license](../../LICENSE).

## Other tools whose docs describe a coding-agent job

- **claude-mem.** A local worker that records tool activity and gives the next session a short index. Hooks and MCP search are documented. Apache-2.0. Optional backup to cmem.ai, and an optional TeamBrain workspace. It fits a single machine that should not run a server. [README](https://github.com/thedotmack/claude-mem). [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md).
- **Mem0.** A memory layer for assistants and agents that keeps user, session and agent state, as a library, a self-hosted server or a cloud platform. For coding agents it documents a Claude Code plugin, a Cursor integration, a hosted MCP server and coding-assistant skills. Apache-2.0. [README](https://github.com/mem0ai/mem0). [ClickHouse Loom vs Mem0](loom-vs-mem0.md).
- **Supermemory.** A memory API and plugins for Claude Code, Muse Code, Cursor, Codex, OpenCode, OpenClaw and Hermes, plus a local install, an MCP URL and connectors the README names. The Claude Code plugin documents session hooks and a shared repository container. MIT. [README](https://github.com/supermemoryai/supermemory). [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md).
- **Zep.** A managed context layer that serves governed context to agents, fully managed or in your cloud. Its Context MCP server serves the signed-in user's graph, and shared context graphs when the project allows them. The plugin files are Apache-2.0; the hosted product is under its service terms. [Zep docs](https://help.getzep.com).
- **Graphiti.** An Apache-2.0 framework for temporal context graphs you operate yourself. Its README says it is a graph framework, and that Zep is the managed context layer (fully managed or in your cloud). [Graphiti README](https://github.com/getzep/graphiti).
- **Cognee.** An Apache-2.0 memory platform that builds a knowledge graph from documents, code and conversations, including a graph of code symbols. Local, self-hosted, or Cognee Cloud. The README says one Postgres instance can hold the memory layer, and warns that using Postgres as a graph store is a demo feature. [README](https://github.com/topoteretes/cognee).
- **MemPalace.** An MIT memory system whose README describes storing conversation history as verbatim text and retrieving it with semantic search, with nothing leaving the machine unless you opt in. [README](https://github.com/MemPalace/mempalace).
- **Basic Memory.** The README leads with a hosted team workspace for Claude, Codex and Cursor, and also documents a local install of Markdown files an MCP client reads and writes. The license is AGPL-3.0. [README](https://github.com/basicmachines-co/basic-memory).
- **codebase-memory-mcp.** A local MIT-licensed knowledge graph of code, docs and infrastructure. Its README says indexing needs no hosted service. [README](https://github.com/DeusData/codebase-memory-mcp).

Git-tracked `AGENTS.md` is the alternative when the rule has to be in every checkout, under the repository's review. The [measured comparison](self-hosted-memory-setups.md#three-setups-on-the-same-repository) runs that setup beside a file-backed MCP server and ClickHouse Loom.

## Where Letta still fits

Stay with Letta when its docs describe the job: agents that are themselves stateful, run through the letta-code harness, stored in Letta Cloud or in local mode, with an organization repository of shared memory and a hosted MCP server that lets other clients create and message Letta agents. Choosing ClickHouse Loom instead means keeping your current coding agents and operating a memory server and ClickHouse beside them, which is the wrong cost when you want the harness and its agent state from one place.

## Sources

Every license and deployment line above comes from the repository or docs linked in that entry. ClickHouse Loom's behavior is specified on the pages linked in its section.
