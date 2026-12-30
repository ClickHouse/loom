---
title: ClickHouse Loom vs Zep and Graphiti
description: Differences between ClickHouse Loom, Zep and Graphiti, where each fits, and the sources for those facts.
seo:
  title: ClickHouse Loom vs Zep and Graphiti
---

# ClickHouse Loom vs Zep and Graphiti

_Updated December 30, 2026. ClickHouse makes ClickHouse Loom. Zep and Graphiti facts are from their repositories and docs, read on that date._

Graphiti builds temporal context graphs. Zep serves those graphs to agents as a context layer. ClickHouse Loom is the server to run when a lesson has to stay attached to indexed code and agents share it under separate credentials.

## Short answer

Use ClickHouse Loom when several agents share one codebase you index, and a lesson that names a function or file has to come back flagged when that code changes. Use Graphiti when you will build and operate the temporal graph yourself. Use Zep when you want that graph as a managed context layer, fully managed or in your cloud. Graphiti's README says neither product is itself an agent-memory product: Graphiti is a framework, and Zep unifies, governs and serves context. This page is ClickHouse Loom's own documentation. The [comparison hub](compare-coding-agent-memory.md) covers the other tools on the same terms.

## When ClickHouse Loom does not fit

Do not pick ClickHouse Loom when you want a temporal graph you assemble, with your own database, model and embedder. That is the framework Graphiti's README describes. Do not pick it when you want Zep to serve governed context graphs, fully managed or in your cloud. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "When does ClickHouse Loom not fit next to Zep and Graphiti?",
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

Graphiti's README table says Zep retrieval is pre-configured and quotes sub-200 ms at scale. That figure is Zep's claim. This page did not reproduce it.

## What differs

|                         | ClickHouse Loom                                                                                                | Graphiti                                                                                                                                                              | Zep                                                                                                   |
| ----------------------- | -------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| What the docs say it is | A server for shared agent memory, documents and a code index. A lesson can be linked to the code it describes. | An open-source framework for temporal context graphs.                                                                                                                 | The context layer that serves governed context graphs to agents. Graphiti is the framework inside it. |
| How you run it          | Self-hosted, with Docker or Kubernetes. Data is in ClickHouse.                                                 | Self-hosted. You bring the graph database, the model and the embedder. The README names Neo4j, FalkorDB, Amazon Neptune and Relate.                                   | Fully managed, or in your cloud.                                                                      |
| Who isolates tenants    | A token scoped to namespaces. A missed row answers as missing.                                                 | The reference MCP server does not authenticate. Any caller can read, change or delete any `group_id`. The README says a production service supplies tenant isolation. | Users sign in. A client searches that user's graph and the shared context graphs the user can access. |
| License                 | Apache-2.0                                                                                                     | Apache-2.0                                                                                                                                                            | The context plugin's files are Apache-2.0. The hosted service is under its terms.                     |

ClickHouse Loom's difference to lead with is memory linked to the code it is about ([memory linked to code](../use-cases/memory-linked-to-code.md)). Graphiti's difference is a fact with a validity window: when it became true, and when it was superseded. The README says old facts are invalidated, not deleted. Zep's difference is operating that graph for you, including the graph database it calls Konig.

The reference MCP server lives in Graphiti's `mcp_server/` directory. Zep's Context MCP server is `https://api.getzep.com/mcp` on managed cloud, and the same `/mcp` path on a BYOC API host. The [context plugin](https://github.com/getzep/zep-context-plugin) installs that server and a skill. Its README says writes go through the MCP tools, and that hooks and auto-ingest of every message are out of scope. It names Claude, ChatGPT, Cursor, Claude Code and Codex CLI.

## Where Graphiti fits

Graphiti fits when the job matches its README:

- You are building temporal context graphs into your own application.
- You will operate the graph database, the model, the embedder, ingestion and access control.
- You want facts with validity windows and provenance back to the episode that produced them.
- Custom entity and edge types as Pydantic models are the ontology you want to define.

## Where Zep fits

Zep fits when you want an enterprise's context unified and served to agents, and you do not want to build that service. The README's choice is fully managed or in your cloud. The Context MCP page is the client path: one URL, a sign-in, and the user's graph.

## Where ClickHouse Loom fits

ClickHouse Loom fits when coding agents share a deployment you run, and a lesson has to stay attached to a function or file in an indexed repository. It also fits when agents that do not write code share facts and documents on that same server. The license is Apache-2.0 ([license](../../LICENSE)).

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [license](../../LICENSE)
- Graphiti: [README](https://github.com/getzep/graphiti), [MCP server](https://github.com/getzep/graphiti/blob/main/mcp_server/README.md), [license](https://github.com/getzep/graphiti/blob/main/LICENSE)
- Zep: [Context MCP](https://help.getzep.com/context-mcp-server), [context plugin](https://github.com/getzep/zep-context-plugin), [terms](https://www.getzep.com/legal/terms/)
