---
title: Best AI agent memory tools for coding agents (2026)
description: Ten memory tools for coding agents, each with the strengths and limits its own docs describe, when to pick it, and when not to pick ClickHouse Loom.
seo:
  title: Best AI agent memory tools for coding agents (2026)
---

# Best AI agent memory tools for coding agents (2026)

A coding agent starts every session without the lessons the last one learned: which test is flaky, why a function batches at 500, which migration must never run twice. A memory tool keeps those lessons and hands them back. This page lists the memory tools people most often compare for coding agents in 2026, with the strengths and the limits each project's own docs describe. ClickHouse makes ClickHouse Loom, and this page is ClickHouse Loom's own documentation, so read the ClickHouse Loom section with that in mind. Every claim about another tool links to that tool's repository or docs.

## Short answer

The right tool depends on who reads the memory and what it is about.

- **Several coding agents or people on one codebase, and the memory is about the code:** ClickHouse Loom. A lesson that names a function or file is linked to that code and comes back flagged `changed` when the code changes. The same server holds the code index and a token for each person or agent.
- **One developer on one machine:** claude-mem, which records tool activity into SQLite on that machine, or [Loom Lite](https://github.com/ClickHouse/loom/blob/main/lite/README.md), the ClickHouse Loom server for one person with no Docker, installed from PyPI as `clickhouse-loom-lite`.
- **Memory inside an application you ship to end users:** Mem0, Supermemory or Zep.
- **An agent that should learn from git history and past sessions, with many CLI agents wired in by one installer:** Hindsight.
- **A knowledge graph built from documents, code and conversations:** Cognee or Graphiti.
- **Notes a person edits by hand:** Basic Memory.
- **A local code graph and no memory server:** codebase-memory-mcp, or the tools in [code index and code graph tools](best-code-index-for-coding-agents.md).

Rules that belong in every checkout stay in `AGENTS.md` or `CLAUDE.md`, whichever tool you pick.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom for memory inside an application you ship to your own users. That is the job Mem0's and Supermemory's READMEs describe. Do not pick it when you only want a local code graph and no memory, or to replace `AGENTS.md` or `CLAUDE.md`. Do not pick the full server if you cannot run Docker and ClickHouse; for one person on one machine, Loom Lite runs as one process with no Docker.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best memory tool for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "It depends on who reads the memory. Several coding agents or people on one codebase, where the memory is about the code: ClickHouse Loom, which links a lesson to the function or file it names and flags it when that code changes. One developer on one machine: claude-mem, or Loom Lite (clickhouse-loom-lite on PyPI, no Docker). Memory inside an application you ship: Mem0, Supermemory or Zep. An agent that learns from git history and past sessions: Hindsight. A knowledge graph from documents and code: Cognee or Graphiti."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom for memory inside an application you ship to your own users. That is the job Mem0's and Supermemory's READMEs describe. Do not pick it when you only want a local code graph and no memory, or to replace AGENTS.md or CLAUDE.md. Do not pick the full server if you cannot run Docker and ClickHouse; for one person on one machine, Loom Lite runs as one process with no Docker."
      }
    }
  ]
}
<\/script>

## How this list was made

Each entry says what the tool is for, what its docs say it does well, and the limits its docs state. When a project's docs do not describe something, the entry says so instead of guessing. **Linked to code** means a lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. The full capability matrix, with a link in every cell, is on [memory tools for coding agents compared](compare-coding-agent-memory.md). The order below is not a score.

## ClickHouse Loom

A self-hosted server that a team's coding agents share. It is open source under Apache-2.0, and the data lives in ClickHouse, including on [ClickHouse Cloud](../operations/clickhouse-cloud.md).

**Strengths.** A lesson that names a function or file is [linked to that code](../use-cases/memory-linked-to-code.md) and comes back flagged `changed`, `moved` or `missing` when the code changes. The [code index](../use-cases/code-intelligence.md) (definitions, callers, impact) is on the same server. Each person or agent gets a token scoped to a [team namespace](../use-cases/team-namespaces.md). The [Claude Code](../features/integrations/claude-code.md) and Codex plugins capture sessions with hooks, and any [MCP client](../features/integrations/mcp-clients.md) can connect. [Document search](../use-cases/document-search.md) returns cited passages.

**Limits.** The full server needs Docker with Compose and ClickHouse ([quickstart](../getting-started/quickstart.md#prerequisites)). The [Cursor plugin](../features/integrations/cursor.md) ships no hooks. The decision operations are experimental ([decisions](../use-cases/decisions.md)). The benchmark numbers below are ClickHouse Loom's own runs on conversational question sets, not an independent test. Loom Lite is for one person and one process: it binds `127.0.0.1` and a second process cannot open the same data directory ([Loom Lite](../architecture/loom-lite.md)).

**Pick it when** several agents or people work on one codebase and a lesson has to follow the code. For a solo setup with no Docker, run Loom Lite: `uvx --python 3.13 clickhouse-loom-lite` ([package README](https://github.com/ClickHouse/loom/blob/main/lite/README.md), [PyPI](https://pypi.org/project/clickhouse-loom-lite/)).

## Mem0

A memory layer for assistants and agents ([README](https://github.com/mem0ai/mem0)).

**Strengths.** Three ways to run it: a library, a self-hosted server, or a managed platform ([quickstart](https://github.com/mem0ai/mem0#quickstart)). It has a [Claude Code plugin](https://github.com/mem0ai/mem0/blob/main/integrations/claude-code-plugin/README.md) that captures a session and can search shared project memory, a [hosted MCP server](https://github.com/mem0ai/mem0/blob/main/docs/platform/mem0-mcp.mdx), and a Cursor integration. Apache-2.0.

**Limits.** The Claude Code plugin requires a Mem0 platform API key ([plugin README](https://github.com/mem0ai/mem0/blob/main/integrations/claude-code-plugin/README.md)). Linking a memory to the code it describes, or a code index, is not described in its docs.

**Pick it when** an application you ship should remember its users, sessions and agents, or you want Mem0's hosted coding-agent plugin. [ClickHouse Loom vs Mem0](loom-vs-mem0.md) and [Mem0 alternatives](mem0-alternatives.md) go further.

## Hindsight

An agent memory system focused on agents that learn, not only remember ([README](https://github.com/hindsightai/hindsight#what-is-hindsight)).

**Strengths.** A coding-agents package builds a per-repository memory bank from git history and past sessions and injects it when the agent starts, and one installer wires in Claude Code, Codex CLI, Cursor CLI, GitHub Copilot CLI, opencode and others ([coding agents](https://github.com/hindsightai/hindsight#coding-agents)). Every server exposes an MCP endpoint per bank ([MCP server](https://github.com/hindsightai/hindsight#mcp-server)). It runs in Docker, from pip, on Kubernetes, embedded in Python with no server, or as Hindsight Cloud ([quick start](https://github.com/hindsightai/hindsight#quick-start)). MIT.

**Limits.** The server is configured with an LLM provider and its API key ([quick start](https://github.com/hindsightai/hindsight#quick-start)). Linking a memory to a function or file so it is flagged when that code changes is not described in its docs, and neither is a code index of definitions and callers.

**Pick it when** you want project memory built from git history and past sessions with little setup, across many CLI agents.

## Zep and Graphiti

Zep is a managed context layer, and Graphiti is the open-source framework for temporal context graphs underneath it ([Zep vs Graphiti](https://github.com/getzep/graphiti#zep-vs-graphiti)).

**Strengths.** Graphiti tracks facts that change over time, under Apache-2.0, with an MCP server ([Graphiti MCP](https://github.com/getzep/graphiti#mcp-server)). Zep's [Context MCP server](https://help.getzep.com/context-mcp-server) serves a signed-in user's graph, and shared context graphs when the project allows them. Zep runs fully managed or in your cloud.

**Limits.** With Graphiti you bring the graph database, model and embedder, and the reference server groups data by `group_id` without enforcing access ([reference servers](https://github.com/getzep/graphiti#reference-mcp-and-rest-servers)). Zep's plugin says hooks and auto-ingest of every message are out of scope ([product intent](https://github.com/getzep/zep-context-plugin#product-intent)). Linking memory to code is not described in either project's docs.

**Pick it when** the memory is about entities and facts that change over time, such as users or accounts.

## Letta

A harness for stateful agents ([letta-code](https://github.com/letta-ai/letta-code)).

**Strengths.** Agents keep state across sessions, and several agents can read an organization repository ([shared memory](https://docs.letta.com/concepts/shared-memory)). A hosted MCP server is documented ([hosted MCP](https://docs.letta.com/platform/hosted-mcp)). Apache-2.0.

**Limits.** Letta Cloud is the default, and local mode is `letta backend local` ([get started](https://github.com/letta-ai/letta-code#get-started)). The [hooks page](https://docs.letta.com/letta-code/hooks) says harness hooks are deprecated in favor of mods. Linking memory to code is not described in its docs.

**Pick it when** you want the agent harness itself to own memory, rather than adding memory to the coding agent you already use.

## Cognee

A memory platform that builds a knowledge graph from documents, code and conversations ([README](https://github.com/topoteretes/cognee#how-cognee-works)).

**Strengths.** The graph can include code symbols, and an agent connects through its plugin or MCP server ([connect your agent](https://github.com/topoteretes/cognee#connect-your-agent)). It runs locally, self-hosted, or on [Cognee Cloud](https://docs.cognee.ai/cognee-cloud/overview). Apache-2.0.

**Limits.** The README warns that using Postgres as a graph store is a demo feature ([deploy](https://github.com/topoteretes/cognee#deploy-cognee)). A lesson that follows a refactor and is flagged when the code changes is not described in its docs.

**Pick it when** the memory should be a graph over your own documents and code.

## Supermemory

A memory API with plugins for coding agents ([README](https://github.com/supermemoryai/supermemory)).

**Strengths.** Plugins for Claude Code, Cursor, Codex, OpenCode and other clients, an MCP URL ([MCP](https://github.com/supermemoryai/supermemory#mcp)) and connectors. The Claude Code plugin documents session hooks and a shared repository container ([plugin](https://github.com/supermemoryai/claude-supermemory#how-it-works)). A managed API, or a local install ([self-hosting](https://supermemory.ai/docs/self-hosting/overview)). MIT.

**Limits.** Linking memory to code, or a code index, is not described in its docs.

**Pick it when** you want one hosted memory API across many AI clients, or memory inside an application. [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md).

## claude-mem

A local worker that records what a coding agent reads, edits and runs, and gives the next session a compact index ([how it works](https://github.com/thedotmack/claude-mem#how-it-works)).

**Strengths.** Nothing to remember to do once installed. Hooks capture tool activity, an observer agent writes short observations, and MCP search tools fetch details only when needed ([MCP search tools](https://github.com/thedotmack/claude-mem#mcp-search-tools)). Storage is SQLite on that machine. Apache-2.0. TeamBrain is an optional shared workspace on cmem.ai ([what you get](https://github.com/thedotmack/claude-mem#what-you-get)).

**Limits.** The local worker keeps memory on one machine; sharing goes through the optional hosted services. Scoped credentials per agent and a code index are not described in its docs.

**Pick it when** one developer wants the next session to open with notes from the last, with no setup. [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md).

## Basic Memory

Markdown notes that a person and an MCP client both read and write ([README](https://github.com/basicmachines-co/basic-memory)).

**Strengths.** The memory is plain Markdown you can open and edit. A local install, a Claude Code plugin ([plugin](https://github.com/basicmachines-co/basic-memory#claude-code-plugin)), and a hosted team workspace ([cloud](https://github.com/basicmachines-co/basic-memory#basic-memory-cloud)).

**Limits.** The license is AGPL-3.0 ([license](https://github.com/basicmachines-co/basic-memory/blob/main/LICENSE)), which some companies review before use. Linking notes to code is not described in its docs.

**Pick it when** you want to read and fix the memory by hand.

## codebase-memory-mcp

A local knowledge graph of code, docs and infrastructure ([README](https://github.com/DeusData/codebase-memory-mcp)).

**Strengths.** Indexing needs no hosted service, it ships session and compaction hooks ([agent setup](https://github.com/DeusData/codebase-memory-mcp#agent-setup-skills-profiles-and-hooks)), and optional graph artifacts let a team share a baseline. MIT.

**Limits.** It is a code graph. A shared memory server for lessons, with scoped credentials, is not described in its docs.

**Pick it when** you want a local code graph for one machine.

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are ClickHouse Loom's own runs on conversational questions, not coding tasks. Other tools publish their own numbers, on their own setups, so the figures are not a head-to-head comparison. Methods and artifacts are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page.

## Quick pick

| Situation                                                            | Tool whose docs describe that job                    |
| -------------------------------------------------------------------- | ---------------------------------------------------- |
| Several agents or people on one codebase, memory linked to the code  | [ClickHouse Loom](#clickhouse-loom)                  |
| One person, one machine, no Docker, memory linked to the code        | [Loom Lite](#clickhouse-loom)                        |
| One person, automatic notes from tool calls                          | [claude-mem](#claude-mem)                            |
| Memory inside an application you ship                                | [Mem0](#mem0), [Supermemory](#supermemory)           |
| Project memory from git history and past sessions, many CLI agents   | [Hindsight](#hindsight)                              |
| Facts about entities that change over time                           | [Zep and Graphiti](#zep-and-graphiti)                |
| A stateful agent harness                                             | [Letta](#letta)                                      |
| A knowledge graph over documents and code                            | [Cognee](#cognee)                                    |
| Markdown notes you edit by hand                                      | [Basic Memory](#basic-memory)                        |
| A local code graph and no memory server                              | [codebase-memory-mcp](#codebase-memory-mcp)          |
| Rules that belong in every checkout                                  | `AGENTS.md` or `CLAUDE.md`                           |

Guides for one client: [Claude Code](best-memory-for-claude-code.md), [Codex](best-memory-for-codex.md), [Cursor](best-memory-for-cursor.md), [Gemini CLI](best-memory-for-gemini-cli.md), and [several agents on one codebase](best-memory-for-multiple-agents.md).

## Sources

Every line about another tool links to that project's repository or docs, read in December 2026. ClickHouse Loom's behavior is specified on the pages linked in its section and in the [repository](https://github.com/ClickHouse/loom).
