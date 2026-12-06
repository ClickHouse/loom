---
title: ClickHouse Loom vs Supermemory
description: ClickHouse makes ClickHouse Loom. This page compares it with Supermemory on plugins, self-hosting, connectors, and where each project's docs say it fits.
seo:
  title: ClickHouse Loom vs Supermemory
---

# ClickHouse Loom vs Supermemory

ClickHouse makes ClickHouse Loom, a memory and code-index server you run. Supermemory is a memory and context engine with a hosted API, coding-agent plugins and a local install. This page states the differences their docs support, and where Supermemory fits.

It does not rank the two. The [comparison hub](compare-coding-agent-memory.md) covers the other tools on the same terms.

## What differs

|                         | ClickHouse Loom                                         | Supermemory                                                                                           |
| ----------------------- | ------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| What the docs say it is | Shared memory linked to indexed code, plus a code index | A memory and context engine: facts from conversations, user profiles, and search over docs and memory |
| How you run it          | Self-hosted. Docker or Kubernetes; data in ClickHouse   | A managed API and console, or a self-hosted install documented beside the README                      |
| Coding agents           | Claude Code, Codex and Cursor through a plugin or MCP   | README plugins for Claude Code, Cursor and Codex, plus an MCP URL                                     |
| Connectors              | Document sources you register on a namespace            | README names Google Drive, Gmail, Notion, OneDrive and GitHub                                         |
| License                 | Apache-2.0                                              | MIT                                                                                                   |

ClickHouse Loom's difference to lead with is memory linked to the code it is about. A lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. [Memory linked to code](../use-cases/memory-linked-to-code.md) is the specification. The [code index](../use-cases/code-intelligence.md) answers definition, caller and impact questions from the repositories you index. Supermemory's README describes plugins that give those coding agents persistent memory, and a memory API for people building products. It does not describe lessons that follow a refactor. This page does not invent a limitation past that.

Both are open source and both can be run on infrastructure you control. ClickHouse Loom's data store is ClickHouse, with Postgres as an option for live memory at first boot ([self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md)). Supermemory's self-hosting overview is the source for its local install. The licenses differ: Apache-2.0 and MIT.

The knowledge-factory corrections loop on ClickHouse Loom is rolling out. A [scripted correction](knowledge-factory-workflow.md) can be reviewed and published. A curator pass that prepares the correction from a report, and the acceptance suite for the workflow, are not part of that script.

## Where Supermemory fits

Supermemory fits when the job matches its README:

- You want the hosted memory API and console, and a plugin for Claude Code, Cursor or Codex that calls it.
- You want the connectors that README names.
- You want the local install its self-hosting docs describe, including the one-binary path the README shows.

## Where ClickHouse Loom fits

ClickHouse Loom fits when the memory should be tied to indexed code, when several agents share it under separate credentials, and when you want the code index and the memory in one server you operate on ClickHouse. [Connect a coding agent](../getting-started/connect-a-coding-agent.md) is the client path. The [license](../../LICENSE) is Apache-2.0.

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md)
- Supermemory: [README](https://github.com/supermemoryai/supermemory), [license](https://github.com/supermemoryai/supermemory/blob/main/LICENSE), [self-hosting](https://supermemory.ai/docs/self-hosting/overview)
