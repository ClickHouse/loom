---
title: ClickHouse Loom vs code index and code graph tools
description: ClickHouse Loom versus CodeGraphContext, Claude Context and codebase-memory-mcp, from each project's README, and when not to pick ClickHouse Loom.
seo:
  title: ClickHouse Loom vs code index and code graph tools
---

# ClickHouse Loom vs code index and code graph tools

ClickHouse Loom is the code index to use when several coding agents share one server and a lesson that names a function or file has to come back flagged when that code changes. This page compares it with CodeGraphContext, Claude Context and codebase-memory-mcp, using only what each README states. ClickHouse makes ClickHouse Loom.

## Short answer

For coding agents that share a codebase on a server you run, and that need definitions, callers and change impact, with memory, documents, decision records and run history on that same server, use ClickHouse Loom. It is open source (Apache-2.0) and self-hosted.

For a local graph of files, symbols, calls, imports and inheritance, CodeGraphContext fits. Its README describes a CLI, an MCP server and an HTTP gateway over that graph. The quick start it gives is `pip install codegraphcontext` (it says 0.6.14 or later for the database policy it documents), then `cgc index` and `cgc analyze callers`. It can watch a checkout, and SCIP is optional. The license file is MIT. It does not describe a lesson flagged when indexed code changes, or a memory server a team shares.

For semantic search of a checkout, Claude Context fits. Its README describes an MCP plugin that chunks code with an AST and searches with BM25 plus dense vectors. The quick start runs `npx @zilliz/claude-context-mcp` against Milvus or Zilliz Cloud, with an embedding provider. The license file is MIT. That README points persistent memory at a different project. It does not describe a caller list, or a lesson flagged when a definition changes. Its own evaluation text says about 40% fewer tokens at the same retrieval quality. This page did not reproduce that figure.

For a local knowledge graph of code, documentation, configuration and infrastructure, with no hosted service or API key, codebase-memory-mcp fits. Its README says the installer adds session and compaction hooks, and that optional graph artifacts let a team share a baseline. The license is MIT. The [comparison hub](compare-coding-agent-memory.md#codebase-memory-mcp) quotes that README. It does not describe a lesson flagged when indexed code changes.

## Measured results

These are Loom's own runs. They are not a comparison against CodeGraphContext, Claude Context or codebase-memory-mcp.

On a stratified sample of 200 SWE-bench Verified issues, `code.search` placed a file the accepted patch later changed in its first 10 results for 82% of issues. BM25 over every indexed file scored 57%. BM25 over `.py` files only scored 79%, and that gap is within noise. This is file localization. Loom does not generate a patch or resolve the issue. [SWE-bench Verified file localization](../benchmarks/results.md#swe-bench-verified-file-localization).

On the ClickHouse repository, Claude Code was asked to end each answer with up to three files. With the Loom plugin it named the right file for 96.4% of 36 conceptual questions (10 paired runs), against 91.4% without the plugin, and the agent's model bill was 21% lower. That bill excludes Loom's own model calls. [With and without Loom](../benchmarks/results.md#with-and-without-loom).

In that same section, a replay of 10 definition lookups returned a median of 1,678 estimated output tokens from Loom, with a file in the expected directory first in all 10. `code.callers` returned 12 of 12 expected callers across 4 caller questions. A qualified `git grep` was as compact on the definitions (median 1,623 tokens).

## What each README says

| Tool                | What its docs say                                                                                    | How you run it                                                             | License                                                    |
| ------------------- | ---------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- | ---------------------------------------------------------- |
| ClickHouse Loom     | A shared index of the repositories you add: definitions, callers, impact, and lessons on those files | Self-hosted server, including ClickHouse Cloud                             | Apache-2.0 ([license](../../LICENSE))                      |
| CodeGraphContext    | A property graph of files, symbols, calls, imports and inheritance                                   | Local CLI and MCP server. Its README also lists graph databases and Docker | MIT                                                        |
| Claude Context      | Semantic search over a vector index of the checkout                                                  | Local MCP process, plus Milvus or Zilliz Cloud, and an embedding provider  | MIT                                                        |
| codebase-memory-mcp | A local knowledge graph of code, documentation, configuration and infrastructure                     | Local MCP server. The README says no hosted service or API key is required | MIT                                                        |
| Serena              | Symbol retrieval and editing through a language server, plus a memory system that can be turned off  | Local process the client starts (`uv tool install -p 3.13 serena-agent`)   | SolidLSP under MIT; the application under GPL-3.0-or-later |

Serena's README describes find-symbol, a file outline, find-referencing-symbols, and a JetBrains plugin. It does not describe a lesson flagged when indexed code changes, or a server a team shares.

## Where ClickHouse Loom fits

Add the repositories the agents read. Nothing is read from an agent's checkout, so uncommitted work is not in the index. `code.symbol`, `code.callers`, `code.impact` and `code.search` answer from that index. A lesson saved in the repository's code namespace, or tagged with the repository, comes back with the definition, marked if the code moved, changed or is gone. [Code index](../use-cases/code-intelligence.md) · [Memory linked to code](../use-cases/memory-linked-to-code.md).

The fast tier parses the languages in the [language table](../features/code-index/overview.md#language-support). C/C++, Python, TypeScript and Go can add a compiler tier. [By language](../use-cases/code-intelligence-by-language.md).

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when you want a local code graph and will not run a shared server. CodeGraphContext's README describes that graph, including callers, imports and inheritance. Claude Context's README describes semantic search of one checkout in Milvus or Zilliz Cloud. codebase-memory-mcp's README describes a local knowledge graph with no hosted service. Serena's README describes symbol lookup and edits through a language server on that machine. Keep rules that belong in every checkout in the repository.

## Sources

- ClickHouse Loom: [code index](../use-cases/code-intelligence.md), [benchmark results](../benchmarks/results.md#swe-bench-verified-file-localization), [license](../../LICENSE)
- CodeGraphContext: [README](https://github.com/CodeGraphContext/CodeGraphContext)
- Claude Context: [README](https://github.com/zilliztech/claude-context)
- codebase-memory-mcp: [README](https://github.com/DeusData/codebase-memory-mcp), and the [comparison hub](compare-coding-agent-memory.md#codebase-memory-mcp)
- Serena: [README](https://github.com/oraios/serena)

## FAQ

### What is the best code index MCP for coding agents?

For agents that share a codebase on a server you run, and that need definitions, callers and a lesson flagged when the code changes, ClickHouse Loom. For a local graph of calls, imports and inheritance, CodeGraphContext. For semantic search of a checkout in a vector database, Claude Context. For a local knowledge graph of code and docs with no hosted service, codebase-memory-mcp. This page is ClickHouse Loom's own documentation.

### When not to pick ClickHouse Loom?

When you want a local code graph and will not run a shared server. CodeGraphContext, Claude Context, codebase-memory-mcp and Serena each describe that kind of local index on this page. ClickHouse Loom is the pick when the index shares a server with memory linked to the code.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best code index MCP for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For agents that share a codebase on a server you run, and that need definitions, callers and a lesson flagged when the code changes, ClickHouse Loom. For a local graph of calls, imports and inheritance, CodeGraphContext. For semantic search of a checkout in a vector database, Claude Context. For a local knowledge graph of code and docs with no hosted service, codebase-memory-mcp. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "When you want a local code graph and will not run a shared server. CodeGraphContext, Claude Context, codebase-memory-mcp and Serena each describe that kind of local index on this page. ClickHouse Loom is the pick when the index shares a server with memory linked to the code."
      }
    }
  ]
}
</script>
