---
title: "Best memory tools for coding agents (2026): an honest comparison"
description: ClickHouse makes ClickHouse Loom, a memory and code-index server for coding agents. This page compares it with other memory tools using only what each project's repository or docs state.
seo:
  title: "Best memory tools for coding agents (2026): an honest comparison"
---

# Best memory tools for coding agents (2026): an honest comparison

ClickHouse makes ClickHouse Loom, a memory and code-index server for coding agents, and this page compares it with other memory tools using only what each project's repository or docs state.

The page does not rank tools. A row says what that project says it is for, how you run it, and its license. Anything this page could not confirm from that project's repository or docs is left out. Published benchmark numbers appear only when they are already in the [Loom benchmark results](../benchmarks/results.md), which this page links.

## What ClickHouse Loom is for

ClickHouse Loom is for coding agents that share a deployment and need a lesson to stay attached to the code it describes. A lesson follows a refactor, is flagged when that code changes, and can appear when an agent reads or edits the code. The same server stores a [code index](../use-cases/code-intelligence.md) of the repositories you add, and Claude Code, Codex and Cursor can share the memory through a plugin or MCP. You run the server yourself, with Docker or on Kubernetes, and the memory and the index are stored in ClickHouse. The license is Apache-2.0.

[Memory linked to code](../use-cases/memory-linked-to-code.md) describes the link states and what a read returns after an edit. [Self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md) covers Docker, Kubernetes, ClickHouse OSS and ClickHouse Cloud. [Connect a coding agent](../getting-started/connect-a-coding-agent.md) is the path for Claude Code, Codex and Cursor. The [Apache-2.0 license](../../LICENSE) is in the repository.

The knowledge-factory corrections loop is rolling out. A [scripted correction](knowledge-factory-workflow.md) can already file a problem against a published definition, prepare a correction from the source document, have an administrator approve the exact text, and serve that revision to a fresh run. The script does not run a curator pass, and its result stays unqualified until that pass is exercised. A curator that prepares the correction from a report, and the acceptance suite for the workflow, are not part of that script. The [knowledge factory](../use-cases/knowledge-factory.md) page is the walkthrough for publishing a document and revising a lesson that cites it.

## The tools

| Tool                | What its docs say it is for                                                                      | How you run it                                                         | License                                                     | Source                                                         |
| ------------------- | ------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------- | ----------------------------------------------------------- | -------------------------------------------------------------- |
| ClickHouse Loom     | Shared memory linked to indexed code, plus a code index, for coding agents on one deployment     | Self-hosted. Docker or Kubernetes; data in ClickHouse                  | Apache-2.0                                                  | [Repository](https://github.com/ClickHouse/loom)               |
| claude-mem          | A local observer that records a coding agent's tool activity and indexes it for the next session | Local worker on the machine the agent uses. Optional backup to cmem.ai | Apache-2.0                                                  | [Repository](https://github.com/thedotmack/claude-mem)         |
| Mem0                | A memory layer that keeps user, session and agent state for assistants and agents                | Library, self-hosted server, or managed platform                       | Apache-2.0                                                  | [Repository](https://github.com/mem0ai/mem0)                   |
| Supermemory         | A memory and context engine, with coding-agent plugins and a memory API                          | Managed API, or self-hosted from its install docs                      | MIT                                                         | [Repository](https://github.com/supermemoryai/supermemory)     |
| Zep                 | An enterprise context layer that serves governed context to agents                               | Fully managed, or in your cloud                                        | Not stated here. The examples repository is not the service | [Zep docs](https://help.getzep.com)                            |
| Graphiti            | A framework for temporal context graphs you build and operate                                    | Self-hosted. You bring the graph database, model and embedder          | Apache-2.0                                                  | [Repository](https://github.com/getzep/graphiti)               |
| Letta               | A platform for stateful agents, including the agent runtime                                      | Local `letta server`, or Letta Cloud                                   | Apache-2.0                                                  | [letta-code](https://github.com/letta-ai/letta-code)           |
| Cognee              | A memory platform that builds a knowledge graph from documents, code and conversations           | Local or self-hosted, or Cognee Cloud                                  | Apache-2.0                                                  | [Repository](https://github.com/topoteretes/cognee)            |
| Basic Memory        | Markdown notes on disk that an MCP client reads and writes                                       | Local install, or an optional cloud                                    | AGPL-3.0 for the local install                              | [Repository](https://github.com/basicmachines-co/basic-memory) |
| codebase-memory-mcp | A local knowledge graph of code, docs and infrastructure for coding agents                       | Local. Its README says indexing needs no hosted service                | MIT                                                         | [Repository](https://github.com/DeusData/codebase-memory-mcp)  |
| mcp-memory-service  | A self-hosted memory service for agent pipelines, over REST and MCP                              | Self-hosted                                                            | Apache-2.0                                                  | [Repository](https://github.com/doobidoo/mcp-memory-service)   |
| Beads               | A task graph and project memory for coding agents                                                | Local CLI. Storage is Dolt                                             | MIT                                                         | [Repository](https://github.com/gastownhall/beads)             |

### claude-mem

claude-mem runs a local worker beside the coding agent. Hooks pass tool activity to that worker, an observer writes short observations, and the next session starts with a compact index. The README names Claude Code, Codex, Cursor and OpenCode, and says Copilot CLI, Goose, Roo Code, Warp and Zed can search memory while their sessions are not recorded. Storage is SQLite, with Chroma for semantic search. Cloud Sync is an optional backup to cmem.ai, and TeamBrain is an optional shared workspace. The license is Apache-2.0.

Sources: [README](https://github.com/thedotmack/claude-mem), [database](https://docs.claude-mem.ai/architecture/database), [Cloud Sync](https://docs.claude-mem.ai/cloud-sync). [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md) is the pair page.

### Mem0

Mem0's README describes a memory layer for assistants and agents that keeps user, session and agent state, for personalized assistants, customer support and similar applications. Its deployment table lists three ways to run it: a library (`pip install mem0ai` or the npm package), a self-hosted server (`docker compose` in the `server/` directory), and a cloud platform. The license is Apache-2.0.

Sources: [README](https://github.com/mem0ai/mem0), [license](https://github.com/mem0ai/mem0/blob/main/LICENSE). [ClickHouse Loom vs Mem0](loom-vs-mem0.md) and [Mem0 alternatives for coding agents](mem0-alternatives.md) continue from here.

### Supermemory

Supermemory's README describes a memory and context engine with a hosted API, plugins for Claude Code, Cursor and Codex, and a local install. The same page names connectors for Google Drive, Gmail, Notion, OneDrive and GitHub. The license file is MIT. Self-hosting is documented separately from the managed console.

Sources: [README](https://github.com/supermemoryai/supermemory), [license](https://github.com/supermemoryai/supermemory/blob/main/LICENSE), [self-hosting](https://supermemory.ai/docs/self-hosting/overview). [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md) is the pair page.

### Zep and Graphiti

Graphiti's README separates the two. Graphiti is an open-source Python framework for temporal context graphs: you supply the graph database, the model and the embedder, and you build ingestion and access control around it. Zep is the managed context layer that serves governed context to agents, fully managed or in your cloud. The README says neither is itself an agent-memory product. Graphiti's license is Apache-2.0. This page does not state a license for Zep's service. The [getzep/zep](https://github.com/getzep/zep) repository holds examples and integrations for Zep Cloud, and its README says it is not the service.

Sources: [Graphiti README](https://github.com/getzep/graphiti), [Graphiti license](https://github.com/getzep/graphiti/blob/main/LICENSE), [Zep examples README](https://github.com/getzep/zep), [Zep docs](https://help.getzep.com).

### Letta

Letta's repository README points current development at [letta-code](https://github.com/letta-ai/letta-code), a platform for stateful agents. `letta server` runs agents locally. Letta Cloud keeps agent memory, identity and conversations available across computers, and chat.letta.com is the browser app. letta-code's license is Apache-2.0.

Sources: [Letta README](https://github.com/letta-ai/letta), [letta-code](https://github.com/letta-ai/letta-code), [letta-code license](https://github.com/letta-ai/letta-code/blob/main/LICENSE).

### Cognee

Cognee's README describes an open-source memory platform that turns documents, code and conversations into a knowledge graph agents can search. It says the default path runs locally, that the memory layer can sit on one Postgres instance, and that Cognee Cloud is the managed option. The license is Apache-2.0.

Sources: [README](https://github.com/topoteretes/cognee), [license](https://github.com/topoteretes/cognee/blob/main/LICENSE), [Cognee Cloud](https://docs.cognee.ai/cognee-cloud/overview).

### Basic Memory

Basic Memory stores knowledge as Markdown files that a person and an MCP client both read and write. The README describes a local install and an optional cloud that syncs those files. The local project's license is AGPL-3.0.

Sources: [README](https://github.com/basicmachines-co/basic-memory), [license](https://github.com/basicmachines-co/basic-memory/blob/main/LICENSE).

### codebase-memory-mcp

codebase-memory-mcp is a local MCP server whose README describes a knowledge graph of code, documentation, configuration and infrastructure, queried by a coding agent or the CLI. It says indexing and graph queries need no hosted service or API key. The license is MIT.

Sources: [README](https://github.com/DeusData/codebase-memory-mcp), [license](https://github.com/DeusData/codebase-memory-mcp/blob/main/LICENSE).

### mcp-memory-service

mcp-memory-service's README describes one self-hosted memory service for agent pipelines, with a REST API, MCP and a knowledge graph. It says embeddings can run locally. The license is Apache-2.0.

Sources: [README](https://github.com/doobidoo/mcp-memory-service), [license](https://github.com/doobidoo/mcp-memory-service/blob/main/LICENSE).

### Beads

Beads is a local CLI. Its README describes a dependency-aware task graph for coding agents, stored in Dolt, and `bd remember` for project facts that a later session can be primed with. `bd init` can install guidance for Claude Code, Codex and Cursor. The license is MIT.

Sources: [README](https://github.com/gastownhall/beads), [license](https://github.com/gastownhall/beads/blob/main/LICENSE).

## Mem0 alternatives for coding agents

[Mem0 alternatives for coding agents](mem0-alternatives.md) lists tools a coding agent can use in Mem0's place, and the situation each project's docs describe. ClickHouse Loom is the alternative when the memory should follow the code it describes and several coding agents share a deployment you run. Mem0 remains the fit its own README describes: a library, a self-hosted server, or the managed platform for user, session and agent memory.

## When to pick something else instead of Loom

Pick the tool whose docs describe the job. The [overview](../getting-started/overview.md#when-it-does-not-fit) says ClickHouse Loom does not fit one process with short-lived memory, or a team that wants an agent framework. A file of notes on one machine is the job Basic Memory and claude-mem describe.

| Situation                                                                 | A tool whose docs describe that job                                         |
| ------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| One machine, automatic notes from tool calls, no database to operate      | [claude-mem](#claude-mem)                                                   |
| Notes as Markdown you and the agent both edit                             | [Basic Memory](#basic-memory)                                               |
| A library in an application, or a managed API for user and session memory | [Mem0](#mem0)                                                               |
| A hosted memory API, coding-agent plugins and connectors                  | [Supermemory](#supermemory)                                                 |
| Temporal graphs you build and operate                                     | [Graphiti](#zep-and-graphiti)                                               |
| A managed enterprise context layer                                        | [Zep](#zep-and-graphiti)                                                    |
| An agent runtime that keeps its own memory                                | [Letta](#letta)                                                             |
| A self-hosted knowledge graph from documents and conversations            | [Cognee](#cognee)                                                           |
| A local code graph, without a shared memory server                        | [codebase-memory-mcp](#codebase-memory-mcp)                                 |
| A self-hosted memory service for agent pipelines                          | [mcp-memory-service](#mcp-memory-service)                                   |
| A task graph and project facts in the repository                          | [Beads](#beads)                                                             |
| Rules that belong in every checkout                                       | [Git-tracked instructions](#three-setups-on-the-same-repository)            |
| One process with short-lived memory, or an agent framework                | [When it does not fit](../getting-started/overview.md#when-it-does-not-fit) |

## FAQ

### What is ClickHouse Loom?

ClickHouse makes ClickHouse Loom. It is an Apache-2.0 server you run yourself. Agents share memory on it, and a lesson can be linked to the indexed code it describes so a later read can say that code changed.

### Which memory tool should a coding agent use?

Use the tool whose stated job matches the next session. ClickHouse Loom, when several coding agents share a deployment and a lesson has to follow the code it describes. A local observer, when one machine should record tool activity without a server. A memory library or a managed API, when an application should remember a user. This page does not rank them.

### What is a Mem0 alternative for a coding agent?

[Mem0 alternatives for coding agents](mem0-alternatives.md) answers that. ClickHouse Loom is one when the memory should be tied to indexed code and shared across coding agents you operate. Mem0's README is the source for when Mem0 itself is the fit.

### When is claude-mem a fit instead of ClickHouse Loom?

When you want a local plugin that records tool activity into SQLite on that machine and injects a short index into the next session, and you do not need a shared server, scoped credentials or a code index. [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md) puts the two side by side.

### Is the knowledge-factory corrections loop available?

It is rolling out. A scripted correction can be reviewed and published. A curator pass that prepares the correction from a report, and the acceptance suite for that workflow, are not part of that script. [Run a correction](knowledge-factory-workflow.md) states what the script covers and what it leaves out.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse makes ClickHouse Loom. It is an Apache-2.0 server you run yourself. Agents share memory on it, and a lesson can be linked to the indexed code it describes so a later read can say that code changed."
      }
    },
    {
      "@type": "Question",
      "name": "Which memory tool should a coding agent use?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Use the tool whose stated job matches the next session. ClickHouse Loom, when several coding agents share a deployment and a lesson has to follow the code it describes. A local observer, when one machine should record tool activity without a server. A memory library or a managed API, when an application should remember a user. This page does not rank them."
      }
    },
    {
      "@type": "Question",
      "name": "What is a Mem0 alternative for a coding agent?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Mem0 alternatives for coding agents are listed on the Mem0 alternatives page. ClickHouse Loom is one when the memory should be tied to indexed code and shared across coding agents you operate. Mem0's README is the source for when Mem0 itself is the fit."
      }
    },
    {
      "@type": "Question",
      "name": "When is claude-mem a fit instead of ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "When you want a local plugin that records tool activity into SQLite on that machine and injects a short index into the next session, and you do not need a shared server, scoped credentials or a code index."
      }
    },
    {
      "@type": "Question",
      "name": "Is the knowledge-factory corrections loop available?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "It is rolling out. A scripted correction can be reviewed and published. A curator pass that prepares the correction from a report, and the acceptance suite for that workflow, are not part of that script."
      }
    }
  ]
}
</script>

## A measured comparison of three self-hosted setups

The rest of this page compares Git-tracked instructions, a file-backed MCP memory server and ClickHouse Loom on one fixture. It is not a ranking of the tools above.

Use the [coding-agent memory selector](https://loom.clickhouse.com/agent-memory-selector)
to choose a setup and copy a checklist for your repository.

## Three setups on the same repository

The fixture contains a Python retry function. A writer saves that `should_retry`
retries on HTTP 503 and points to the source revision. A fresh reader retrieves the
same decision. The fixture then changes the function to retry on HTTP 429, without
changing the saved decision. After reading it again, the reviewer records a correction.

| What the reader checks                      | Git-tracked `AGENTS.md`                                                                           | File-backed MCP reference server                                                                           | Loom                                                                                                   |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| Did the decision survive a fresh session?   | A fresh checkout contained the exact note and source revision.                                    | A separate MCP process retrieved the exact observation from the shared JSONL file.                         | A separate MCP session retrieved the same memory ID, value, and source revision.                       |
| Did the read warn that the source changed?  | The note was unchanged. Comparing its recorded revision to the current revision exposed the edit. | The read still returned the original observation. Comparing the recorded revision in Git exposed the edit. | After indexing, the original lesson returned `changed` and the exact commit that altered the function. |
| Could an operator attribute the correction? | `git log` reported both commit authors for the note.                                              | The graph returned both observations. Those records carried no writer or revision fields.                  | A scoped SQL reader retrieved the two values, version numbers, and authenticated writer identities.    |

The Git author is commit metadata. The Loom SQL actor is the subject of the credential
that performed the write. The reference server's second observation was explicitly
appended by the reviewer. It does not establish which statement is current.

## Check access across projects

The authorized reviewer retrieved the decision by key over HTTP. A third identity
with viewer access to a different project namespace in the same organization made the
same request and received `403`. The other two setups use access to the repository or
storage file. The fixture does not test repository or filesystem permissions.

When separate teams share a deployment, check both an allowed handoff and a refused
read before adding project data. Use the [cross-client access checks](../getting-started/evaluate.md#shared-memory-across-clients)
to test semantic search, lookup by memory ID, and expired credentials as separate cases.

## Operating trade-offs

- **Git instructions.** Put rules every checkout needs under existing repository review
  and access controls. Readers need the relevant checkout. Record a source revision
  when a decision refers to code that can change independently of the instruction file.
- **File-backed MCP memory.** Give both clients access to the same durable storage path
  and back up that file. The test used sequential processes on one host. Configure
  filesystem permissions for the people and processes allowed to read it.
- **Loom.** Run the server and ClickHouse, provision scoped credentials, and configure
  the repository index if you need code-change checks. Back up the stores you operate.
  A code change is surfaced after indexing. The reviewer still validates the current
  behavior before using the lesson.

To try the Loom workflow yourself, [pass a decision between coding clients](../getting-started/connect-a-coding-agent.md#verify-shared-memory-between-claude-code-and-codex),
[check what happens after its code changes](../use-cases/memory-linked-to-code.md#check-a-lesson-after-a-code-edit),
or [read a correction's version history in SQL](../use-cases/self-hosted-clickhouse.md#audit-a-changed-decision-with-sql).

If the team is deciding between options, run a small pilot on a repository it maintains.
Keep the same tasks, starting revisions, and acceptance tests. Count model use, indexing,
maintenance, and human review time before assigning a budget. See the
[paired coding-task scorecard](../getting-started/evaluate.md#compare-coding-agents-with-and-without-memory).

## What changed in a paired coding-agent test?

Claude Code answered 36 file-location questions on the ClickHouse repository in ten
pairs of runs per question. Both setups had the same local tools. The Loom setup
also had the plugin and indexed code tools. The correct file appeared among the
first three named files in 96.4% of Loom runs and 91.4% of baseline runs.

Mean session model cost fell from $0.096 to $0.076 per question. The
[benchmark results](../benchmarks/results.md#with-and-without-loom) also say a question
takes longer on the clock with Loom, because the plugin's per-prompt search and the MCP
round trips add latency. The cost covers the agent's model bill. Include
server model calls, indexing, and hosting when estimating the full cost of a deployment.
The test scored file identification. Use your repository's acceptance tests to
measure whether the resulting patches pass review and CI.

The [paired benchmark](../benchmarks/results.md#with-and-without-loom) includes the
setup, raw runs, and answer-quality results for other repository questions.

## Move a saved decision to a fresh setup

The fixture copies the corrected retry decision into fresh storage, then reads it
with a new checkout or client. This checks what a team can take when it moves its
memory setup.

| Setup                            | What the new reader recovered                                                                                                                                                                                          |
| -------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Git-tracked `AGENTS.md`          | A fresh checkout contained the corrected rule. Its Git history still contained the earlier rule.                                                                                                                       |
| File-backed MCP reference server | A new server read both observations from a copy of the JSONL file. A reader still had to decide which one applied.                                                                                                     |
| Loom                             | A source viewer exported the corrected rule as Markdown. A separate writer imported the bundle into an empty namespace. A viewer there read the corrected value under the same key and saw the importer as its writer. |

The Loom test moves the current decision within one deployment. A Markdown export
omits the source namespace's grants and full version history. Use the [portability walkthrough](../features/integrations/okf.md#test-agent-memory-portability)
to repeat the check with different deployments.

## Shared memory between Claude Code and Codex

In two local trials, Claude Code stored a different value over MCP and a fresh Codex
session retrieved it by key. The clients used the same local model and separate writer
and viewer credentials for the same namespace. The reader received only the key and
namespace. An independent MCP read confirmed each write before the reader started.

Tool configuration affects the handoff. An initial Claude Code attempt made no tool
call. Both trials succeeded when the prompt named the write tool as registered by
the client and the test allowed only that tool. The reverse attempt stopped when
Codex's approval policy refused the write. A successful read therefore verifies the
reader's access. A handoff also requires the writer to execute the write.

Use the [cross-client handoff procedure](../getting-started/connect-a-coding-agent.md#verify-shared-memory-between-claude-code-and-codex)
with your own clients, model, and credentials. Check the tool result for the exact
value and writer identity as well as the agent's final answer.

## Reproduce the comparison

In the [source-change playground](https://loom.clickhouse.com/playground/source-change),
edit the sample retry rule and switch branches to see how the saved lesson state changes.
The site runs Loom's code-link check on the sample definition and shows the response for each edit.

To run the full evaluation, open the
[Coding-agent memory evaluation workflow](https://github.com/ClickHouse/loom/actions/workflows/memory-evaluation.yml)
and choose **Run workflow**. GitHub shows that button when you have write access.
If you need a repository you can write to, fork Loom, enable Actions in your fork,
and open **Coding-agent memory evaluation** there. A successful run posts a summary
and a `memory-evaluation` JSON artifact. It uses a temporary ClickHouse container
on the hosted runner and needs no service credentials.

Clone the [Loom repository](https://github.com/ClickHouse/loom) and run these commands
from its root. Use Docker, Node.js 24 or later with npm, Git, `jq`, `curl`, and `uv`.

```bash
uv sync --locked --python 3.12 --extra dev --extra code
bash examples/run_coding_agent_memory_comparison.sh
```

The runner creates a temporary repository, storage file, local server, and ClickHouse
container. It installs `@modelcontextprotocol/server-memory@2.2.1` as the MCP reference
arm and prints the two source revisions, the fields returned by the graph, the
project-access and portability results, and the observed author and version records.
If a default port is taken, set
`COMPARISON_CH_HTTP_PORT`, `COMPARISON_CH_NATIVE_PORT`, or `COMPARISON_API_PORT` to
unused ports before running it.

The runner uses separate MCP sessions to check exact-key reads, project access, source
changes, and portability in one storage fixture. The [paired coding-agent test](#what-changed-in-a-paired-coding-agent-test)
measures file identification, session model cost, and elapsed time separately.

[Read how Loom tracks code-linked decisions](../use-cases/memory-linked-to-code.md) or
[query memory history with SQL](../use-cases/self-hosted-clickhouse.md#audit-a-changed-decision-with-sql).
