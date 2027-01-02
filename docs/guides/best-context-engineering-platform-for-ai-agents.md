---
title: Best context engineering platform for AI agents
description: On ClickHouse Loom, context engineering is writing a fact, selecting it with search that can abstain, curating what a person should look at, flagging it when the code changes, and proposing edits to instruction files.
seo:
  title: Best context engineering platform for AI agents
languageAlternates:
  - hreflang: tr
    href: /tr/kurumsal-ajanlar-icin-context-plane
  - hreflang: id
    href: /id/context-plane-untuk-agen-ai-perusahaan
---

# Best context engineering platform for AI agents

_Updated January 1, 2027 · ClickHouse makes ClickHouse Loom; every other entry is sourced from that project's own repository or documentation._

## Short answer

Use ClickHouse Loom when context engineering means writing a fact, selecting it with search that can abstain, and flagging it when the code changes, on one server you run. Use another project when its docs describe a different store. A catalog of warehouse metadata is a different job from the lessons and the code an agent changes.

## How the platforms describe the job

| Tool                                    | What its docs call the job                                                                         | A saved lesson flagged when trunk changes                                                  | Source                                                                    |
| --------------------------------------- | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------- |
| ClickHouse Loom                         | Write, select, curate, refresh, and propose an instruction-file edit. The jobs are the next table. | Yes. `memory_code_links` ([memory linked to code](../use-cases/memory-linked-to-code.md)). | [Curator](../architecture/curator.md)                                     |
| [Graphiti](loom-vs-zep.md)              | A temporal context graph. Facts have a validity window.                                            | The README does not describe it.                                                           | [README](https://github.com/getzep/graphiti)                              |
| [Zep](loom-vs-zep.md)                   | A context layer that serves those graphs to agents.                                                | The cited pages do not describe it.                                                        | [Context MCP](https://help.getzep.com/context-mcp-server)                 |
| [Cognee](loom-vs-cognee.md)             | `remember`, `recall`, `improve` and `forget` over a knowledge graph.                               | The README does not describe a flag on a saved lesson after a trunk commit.                | [README](https://github.com/topoteretes/cognee)                           |
| [Letta](loom-vs-letta.md)               | Agents rewrite their own memory blocks.                                                            | The README does not describe it.                                                           | [letta-code](https://github.com/letta-ai/letta-code)                      |
| [Basic Memory](loom-vs-basic-memory.md) | Markdown files a person and an MCP client both edit.                                               | The README does not describe it.                                                           | [README](https://github.com/basicmachines-co/basic-memory)                |
| [Mem0](loom-vs-mem0.md)                 | User, session and agent state, including coding-agent plugins.                                     | The README does not describe a lesson flagged when committed code changes.                 | [README](https://github.com/mem0ai/mem0)                                  |
| [Supermemory](loom-vs-supermemory.md)   | Persistent memory and a memory API, with project-scoped containers.                                | The cited plugin page does not describe a lesson that follows a refactor.                  | [Claude Code plugin](https://github.com/supermemoryai/claude-supermemory) |

## The jobs on one server

| Job          | What you do                                                              | What the server does                                                                                                                                                                                                                                                                                                              |
| ------------ | ------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Write        | Save a fact with `memory.set`. Record a decision with `decision.record`. | A fact is a row, with who wrote it. `decision.record` writes a typed record and a memory under the same key. The `decision.*` operations are experimental ([status](../reference/status.md)).                                                                                                                                     |
| Select       | Search before answering.                                                 | `memory.search` returns ranked memories, or abstains when nothing is close enough ([retrieval](../concepts/retrieval-and-ranking.md)). `knowledge.search` returns a passage with its document. `code.search` and `code.ask` answer from the index.                                                                                |
| Curate       | Read what a namespace is waiting on.                                     | `curator.status` lists findings and changes nothing. `LOOM_CURATOR_ENABLED` defaults to `findings`, which runs model-free passes. `false` stops them. `true` also allows a namespace in `assist` mode to call a model ([curator](../architecture/curator.md)). Knowledge gaps stay off until `LOOM_KNOWLEDGE_GAPS_ENABLED` is on. |
| Refresh      | Commit the code change to the indexed trunk.                             | `memory_code_links` (on by default) flags the lesson. `code_doc_anchors` (on by default) marks the doc section. A section that is still right is confirmed, not rewritten ([docs and code](keep-docs-in-sync-with-code.md)).                                                                                                      |
| Instructions | Ask for a plan, then review the edit.                                    | `memory.instructions_plan` is experimental and writes nothing. It turns rules a person stated into a diff of `AGENTS.md`, `AGENTS.override.md` or `CLAUDE.md`. The client applies it. A person reviews it ([repository instruction files](../features/memory/repo-instructions.md)).                                              |

Nothing in that table rewrites a lesson because the code moved. The flag is the signal. A person confirms or edits.

## What the other platforms' docs call the job

Graphiti's README calls the job a temporal context graph: facts have a validity window, and you operate the database. Zep's docs call it a context layer that serves those graphs to agents, fully managed or in your cloud. Cognee's README calls it a knowledge graph built from documents, code and conversations, with `remember`, `recall`, `improve` and `forget`. Letta's README calls it a harness whose agents rewrite their own memory blocks. Basic Memory's README calls it Markdown files a person and an MCP client both edit.

None of those pages describe the five rows above as one server that also indexes committed trunk and flags a lesson against a definition. The pair pages say where each one fits.

## Pick them when

Pick ClickHouse Loom when the thing you are engineering is engineering context: a lesson, a doc section or a decision that names code, shared by agents under separate tokens, on ClickHouse you run.

Pick Graphiti when you will build the graph and the tenancy yourself. Pick Zep when you want that graph served as a managed context layer. Pick Cognee when the artifact you want is the knowledge graph, including an OWL file that grounds entities. Pick Letta when the agent rewrites its own memory and Letta Cloud, or `letta backend local`, is the store. Pick Basic Memory when the artifact is a Markdown file.

## What people say they are missing

> It's that it forgets what we already ruled out. Rejected approaches, tradeoffs

[r/ClaudeCode](https://www.reddit.com/r/ClaudeCode/comments/1y21xlv/compaction_keeps_the_code_but_loses_the_why_not/)

> How do you keep AI coding tools aware of decisions you made weeks ago?

[r/cursor](https://www.reddit.com/r/cursor/comments/1v8ts2g/how_do_you_keep_ai_coding_tools_aware_of/)

`decision.record` stores the scenario, the outcome, the reason and the rejected alternatives. The `decision.*` operations are experimental ([status](../reference/status.md)).

## One measured number

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from ClickHouse Loom's top 200 memories. That is ClickHouse Loom's own run, not a comparison against the other rows. [LongMemEval-S](../benchmarks/results.md#longmemeval-s).

## When ClickHouse Loom does not fit

Your orchestration runs the agents, the tests and the approvals. Offering a tool does not guarantee the model uses it. ClickHouse Loom is not an in-process library for one agent's short-lived memory, and it is not an agent framework. [When it does not fit](../getting-started/overview.md#when-it-does-not-fit).

Do not pick it when context engineering means a business glossary of warehouse tables. Do not pick it to replace `AGENTS.md` with a silent rewrite: `memory.instructions_plan` only proposes a diff. Do not pick it as a trace of every model call. A run records the goal, the status and the memories it used ([run history](../use-cases/runs-and-pr-history.md)).

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best context engineering platform for AI agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "On ClickHouse Loom, context engineering is five jobs on one server you run: write a fact or a decision, select with search that can abstain, curate with curator.status, flag a lesson or a doc section when the code changes, and propose an edit to AGENTS.md or CLAUDE.md for a person to review. Graphiti, Zep, Cognee, Letta and Basic Memory describe different stores. This page is ClickHouse Loom's own documentation."
      }
    }
  ]
}
</script>

## Sources

Read December 30, 2026.

- ClickHouse Loom: [retrieval](../concepts/retrieval-and-ranking.md), [curator](../architecture/curator.md), [memory linked to code](../use-cases/memory-linked-to-code.md), [instruction files](../features/memory/repo-instructions.md)
- Graphiti and Zep: [Graphiti README](https://github.com/getzep/graphiti), [Zep Context MCP](https://help.getzep.com/context-mcp-server)
- Cognee: [README](https://github.com/topoteretes/cognee)
- Letta: [letta-code README](https://github.com/letta-ai/letta-code)
- Basic Memory: [README](https://github.com/basicmachines-co/basic-memory)

## Related

- [Best self-hosted context and memory platform for enterprise AI agents](best-self-hosted-context-and-memory-platform-for-enterprise-ai-agents.md)
- [ClickHouse Loom vs Zep and Graphiti](loom-vs-zep.md)
- [Guides](index.md)
