---
title: Mem0 alternatives for coding agents
description: ClickHouse makes ClickHouse Loom. This page lists memory tools a coding agent can use instead of Mem0, from each project's repository or docs, and where Mem0 still fits.
seo:
  title: Mem0 alternatives for coding agents
---

# Mem0 alternatives for coding agents

ClickHouse makes ClickHouse Loom, and this page lists memory tools a coding agent can use instead of Mem0. Each entry uses that project's repository or docs, and says which situation those docs describe. It does not rank the tools.

The [comparison hub](compare-coding-agent-memory.md) is the full table, including deployment and license. [ClickHouse Loom vs Mem0](loom-vs-mem0.md) is the pair page. Mem0's own description is a memory layer for assistants and agents, with a library, a self-hosted server and a managed platform ([Mem0 README](https://github.com/mem0ai/mem0)).

## ClickHouse Loom

ClickHouse Loom is the alternative when the memory should be linked to the code it describes. A lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. Claude Code, Codex and Cursor can share that memory on a server you run, with the data in ClickHouse. The license is Apache-2.0.

The [code index](../use-cases/code-intelligence.md) sits on the same server. The knowledge-factory corrections loop is rolling out: a [scripted correction](knowledge-factory-workflow.md) can be reviewed and published, and a curator pass that prepares the correction from a report is not part of that script.

Sources: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md), [license](../../LICENSE).

## Other tools whose docs describe a coding-agent job

- **claude-mem.** A local worker that records tool activity and gives the next session a short index. Apache-2.0. Optional backup to cmem.ai. It fits a single machine that should not run a server. [README](https://github.com/thedotmack/claude-mem). [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md).
- **Supermemory.** A memory API and plugins for Claude Code, Cursor and Codex, plus a local install and connectors the README names. MIT. [README](https://github.com/supermemoryai/supermemory). [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md).
- **Graphiti.** An Apache-2.0 framework for temporal context graphs you operate yourself. Its README says it is a graph framework, and that Zep is the managed context layer (fully managed or in your cloud). [Graphiti README](https://github.com/getzep/graphiti).
- **Letta.** A platform for stateful agents. The current source, letta-code, is Apache-2.0. `letta server` runs locally; Letta Cloud keeps agent memory across computers. [letta-code](https://github.com/letta-ai/letta-code).
- **Cognee.** An Apache-2.0 memory platform that builds a knowledge graph from documents, code and conversations. Local, self-hosted, or Cognee Cloud. [README](https://github.com/topoteretes/cognee).
- **Basic Memory.** Markdown files an MCP client reads and writes. The local license is AGPL-3.0. A cloud is optional. [README](https://github.com/basicmachines-co/basic-memory).
- **codebase-memory-mcp.** A local MIT-licensed knowledge graph of code, docs and infrastructure. Its README says indexing needs no hosted service. [README](https://github.com/DeusData/codebase-memory-mcp).
- **mcp-memory-service.** A self-hosted Apache-2.0 memory service for agent pipelines, over REST and MCP. [README](https://github.com/doobidoo/mcp-memory-service).
- **Beads.** A local MIT-licensed CLI. A dependency-aware task graph in Dolt, and `bd remember` for project facts. [README](https://github.com/gastownhall/beads).

Git-tracked `AGENTS.md` is the alternative when the rule has to be in every checkout, under the repository's review. The [measured comparison](compare-coding-agent-memory.md#three-setups-on-the-same-repository) runs that setup beside a file-backed MCP server and ClickHouse Loom.

## Where Mem0 still fits

Stay with Mem0 when its README describes the job: a library embedded in an application, a self-hosted server for a team, or the managed platform, for user, session and agent memory. Those three are the rows in its deployment table. Choosing ClickHouse Loom instead means operating the server and ClickHouse, which is the wrong cost when one process only needs a library.

## Sources

Every license and deployment line above comes from the repository linked in that entry. ClickHouse Loom's behavior is specified on the pages linked in its section, not on Mem0's site.
