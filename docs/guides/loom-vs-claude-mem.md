---
title: ClickHouse Loom vs claude-mem
description: ClickHouse makes ClickHouse Loom. This page compares it with claude-mem on session notes, shared deployments, and where each project's docs say it fits.
seo:
  title: ClickHouse Loom vs claude-mem
---

# ClickHouse Loom vs claude-mem

ClickHouse makes ClickHouse Loom, a memory and code-index server you run for a deployment. claude-mem is a local worker that records a coding agent's tool activity and indexes it for the next session. This page states the differences their docs support, and where claude-mem fits.

It does not rank the two. The [comparison hub](compare-coding-agent-memory.md) covers the other tools on the same terms.

## What differs

|                         | ClickHouse Loom                                                                                      | claude-mem                                                                                                                                                        |
| ----------------------- | ---------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| What the docs say it is | Shared memory linked to indexed code, plus a code index                                              | A local observer. The next session starts from a compact index of observations                                                                                    |
| How you run it          | Self-hosted server. Docker or Kubernetes; data in ClickHouse                                         | A local worker on the machine the agent uses. SQLite, with Chroma for semantic search                                                                             |
| Who shares the memory   | Agents that hold a token for the namespace. Claude Code, Codex and Cursor are the documented clients | The README names Claude Code, Codex, Cursor and OpenCode. It says Copilot CLI, Goose, Roo Code, Warp and Zed can search, and that their sessions are not recorded |
| Optional hosted piece   | None described. You run the server                                                                   | Cloud Sync backs memory up to cmem.ai. TeamBrain is an optional shared workspace                                                                                  |
| License                 | Apache-2.0                                                                                           | Apache-2.0                                                                                                                                                        |

ClickHouse Loom's difference to lead with is memory linked to the code it is about. A lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. [Memory linked to code](../use-cases/memory-linked-to-code.md) specifies the link states. claude-mem's README describes observations of tool activity and a session-start index. It does not describe lessons that follow a refactor. This page does not turn that absence into a claim about a feature the README never names.

Both can sit beside Claude Code, Codex and Cursor. ClickHouse Loom reaches them through a [plugin or MCP](../getting-started/connect-a-coding-agent.md), with a credential scoped to a namespace. claude-mem installs hooks on the machine and writes to `~/.claude-mem/claude-mem.db`.

The [code index](../use-cases/code-intelligence.md) is part of ClickHouse Loom and is not part of claude-mem's architecture pages. The knowledge-factory corrections loop on ClickHouse Loom is rolling out: a [scripted correction](knowledge-factory-workflow.md) can be reviewed and published, and a curator pass that prepares the correction from a report is not part of that script.

## Where claude-mem fits

claude-mem fits when one developer wants the next session on that machine to open with notes from the last one, and does not want to run a server or ClickHouse. Its README is the source for the install (`npx claude-mem install`), the local worker, and the optional Cloud Sync backup.

## Where ClickHouse Loom fits

ClickHouse Loom fits when more than one agent or person must read the same memory under separate credentials, when a lesson must be checked against the current source, or when the team wants a code index beside the memory. [Self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md) is the deployment. The [license](../../LICENSE) is Apache-2.0.

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [connect a coding agent](../getting-started/connect-a-coding-agent.md)
- claude-mem: [README](https://github.com/thedotmack/claude-mem), [database](https://docs.claude-mem.ai/architecture/database), [Cloud Sync](https://docs.claude-mem.ai/cloud-sync), [license section](https://github.com/thedotmack/claude-mem#license)
