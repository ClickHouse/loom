---
title: ClickHouse Loom vs Serena, CodeGraph and other code graph tools
description: ClickHouse Loom keeps one shared code index and flags a lesson when committed code changes. Serena queries the open project through a language server. CodeGraph watches one checkout.
seo:
  title: ClickHouse Loom vs Serena, CodeGraph and other code graph tools
---

# ClickHouse Loom vs Serena, CodeGraph and other code graph tools

_Updated January 1, 2027. ClickHouse makes ClickHouse Loom. Serena and CodeGraph facts are from their READMEs, read on that date. The other tools are compared on the two pages linked below, from their own docs._

ClickHouse Loom is the index to run when several coding agents share one server and a lesson that names a function or file has to come back flagged when that code changes. Serena and CodeGraph answer a different checkout.

## Short answer

Use ClickHouse Loom for one shared graph of committed trunk, plus the memory and the documents on that server. Use CodeGraph when one developer wants a local graph that updates on every file change, including uncommitted edits. Use Serena when the agent should query and edit the open project through a language server. The full tables, including Graphify, codebase-memory-mcp, CodeGraphContext, Repowise, SpannerCG and the others, are [ClickHouse Loom vs code index and code graph tools](best-code-index-for-coding-agents.md) and [Best self-hosted code graph for AI coding agents](best-self-hosted-code-graph-for-ai-coding-agents.md). This page does not copy those tables. This page is ClickHouse Loom's own documentation.

## What the three READMEs say

|                          | ClickHouse Loom                                                                             | CodeGraph                                                                                                                      | Serena                                                                                                                                                                          |
| ------------------------ | ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| What it answers          | Definitions, callers and impact on the committed trunk, for every client of one server.     | A local knowledge graph of the project. The README says auto-sync is on by default and the graph updates on every file change. | Symbol retrieval, editing and refactoring through a language server. The README says the language-server backend covers the languages that backend supports, and names over 40. |
| Where it runs            | A server you run. Nothing is read from an agent's checkout.                                 | On the machine. The README says the database is local SQLite and no data leaves the machine.                                   | A local process the client starts. Install is `uv tool install -p 3.13 serena-agent`.                                                                                           |
| Memory next to the graph | A lesson on a definition is flagged `fresh`, `moved`, `changed`, `unresolved` or `missing`. | The README does not describe a shared memory server or that flag. It says a hosted product is on a waitlist.                   | A memory system for long-lived workflows. The README says it can be turned off. It does not describe the flag.                                                                  |
| License                  | Apache-2.0                                                                                  | MIT                                                                                                                            | SolidLSP under MIT. The application under GPL-3.0-or-later. The README says a distribution that combines both is under the GPL.                                                 |

CodeGraph's indexer is a Rust program that parses with tree-sitter. The shortcut the README gives is `npx @colbymchenry/codegraph`. Serena's tools are MCP tools over the language server, and the README also describes a JetBrains backend.

## Pick them when

Pick CodeGraph when the graph has to include files that are not committed, on one machine, and you do not want a server. The watcher is the point of that README.

Pick Serena when the agent needs IDE-shaped operations on the project it has open: find a symbol, list references, rename. The memory it ships is optional and local. A team that must share one index still needs a server.

Pick another local graph when its README is the closer match. [The code index page](best-code-index-for-coding-agents.md) and [the self-hosted code graph page](best-self-hosted-code-graph-for-ai-coding-agents.md) quote those READMEs. Copying the rows here would only drift.

## Where ClickHouse Loom fits

ClickHouse Loom fits when several people, or several agents, must see the same callers and the same lessons. The index is a bare git mirror. `code_ingest` re-parses a merge with tree-sitter. SCIP adds exact edges and trails the fast tier ([code index](../use-cases/code-intelligence.md)). A lesson saved against a definition is rechecked by `memory_code_links` ([memory linked to code](../use-cases/memory-linked-to-code.md)).

## When ClickHouse Loom does not fit

Do not pick ClickHouse Loom to index uncommitted edits. CodeGraph watches that checkout. Do not pick it when the agent only needs a language server against the open project and a shared server is unwanted. Serena is that process. One person who still wants ClickHouse Loom's index, without Docker, runs Loom Lite with `loom lite` (package command `clickhouse-loom-lite`). The engine is chDB and starts its own Keeper ([Loom Lite](../use-cases/loom-lite.md)). Lite still indexes the mirror, not the uncommitted checkout.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How does ClickHouse Loom compare to Serena, CodeGraph and other code graph tools?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom is one shared index of committed trunk, and a lesson that names a function is flagged when that code changes. CodeGraph is a local graph that updates on every file change, including uncommitted edits. Serena queries the open project through a language server, and its memory system can be turned off. Other local graphs are compared on the code index page and the self-hosted code graph page. This page is ClickHouse Loom's own documentation."
      }
    }
  ]
}
</script>

## Sources

- ClickHouse Loom: [code index](../use-cases/code-intelligence.md), [memory linked to code](../use-cases/memory-linked-to-code.md), [license](../../LICENSE)
- CodeGraph: [README](https://github.com/colbymchenry/codegraph), read December 30, 2026
- Serena: [README](https://github.com/oraios/serena), read December 30, 2026
- The other tools: [code index tools](best-code-index-for-coding-agents.md), [self-hosted code graph](best-self-hosted-code-graph-for-ai-coding-agents.md)
