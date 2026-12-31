---
title: Best self-hosted code graph for AI coding agents (2026)
description: "Compare self-hosted code graphs that Claude Code, Codex and Cursor can query: ClickHouse Loom, CodeGraph, GitNexus, Graphify, codebase-memory-mcp, Repowise, Serena, SpannerCG and more."
seo:
  title: "Best self-hosted code graph for AI coding agents (2026)"
---

# Best self-hosted code graph for AI coding agents (2026)

_Updated December 30, 2026 · ClickHouse makes ClickHouse Loom; every other entry is sourced from that project's own repository or documentation._

This page compares self-hosted code graphs that Claude Code, Codex and Cursor can query, and says when one shared graph fits a team and when a graph on one laptop fits one developer.

## Short answer

For a team whose coding agents share one codebase, ClickHouse Loom provides one self-hosted graph. Tree-sitter parses each merge from a bare git mirror, and SCIP adds exact edges for the languages it covers. Agents ask for callers and impact, and a lesson saved against a symbol comes back with that symbol. ClickHouse makes ClickHouse Loom. For one developer on one machine who needs the graph to include live uncommitted edits, CodeGraph or codebase-memory-mcp fits that checkout.

## What a code graph gives a coding agent

A code graph answers three questions a text search leaves open: where a symbol is defined, who calls it, and what a change reaches. The agent reads those files instead of opening every file that mentions the name. `code.symbol`, `code.callers` and `code.impact` are those questions on ClickHouse Loom. `code.search` still finds the file when the question is a description rather than a name.

These figures are Loom's own runs. They are not a comparison against the other tools on this page.

On a stratified sample of 200 SWE-bench Verified issues, `code.search` placed a file the accepted patch later changed in its first 10 results for 82% of issues (hit@10 0.82). BM25 over every indexed file scored 57% (hit@10 0.57). BM25 over `.py` files only scored 79% (hit@10 0.79), and the results page calls that gap not distinguishable. This is file localization. Loom does not generate a patch or resolve the issue. [SWE-bench Verified file localization](../benchmarks/results.md#swe-bench-verified-file-localization).

The same results page replays 10 definition lookups and 4 caller questions as `git grep` on a ClickHouse checkout. Whole-word grep returned a median of 29,061 tokens over 227 files for the definitions, and matched 4 of 12 expected caller entries. Loom returned a median of 1,678 tokens, with a file in the expected directory first on all 10 definitions, and `code.callers` returned 12 of 12 expected callers. A qualified substring grep was as compact on the definitions (median 1,623 tokens over 25 files). [With and without Loom](../benchmarks/results.md#with-and-without-loom).

## How the code graphs compare

Every cell is taken from that project's README or docs, linked under [Sources](#sources). "Not described" means that source does not say. This page did not run the other tools.

| Tool                    | Runs where (shared server vs local)                                              | Indexer (tree-sitter / SCIP / LSP)                                                                   | Sees uncommitted edits                                                       | Links to team memory/docs                                                                                   | Storage                                                     | License                                                    |
| ----------------------- | -------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------- | ---------------------------------------------------------- |
| **ClickHouse Loom**     | Shared server. One machine runs Loom Lite                                        | tree-sitter on each merge, plus SCIP                                                                 | No. Nothing is read from an agent checkout                                   | Yes. Lessons attach to the same symbols and come back marked if the code moved, changed, or is gone         | ClickHouse. Loom Lite uses chDB embedded Keeper             | Apache-2.0 ([license](../../LICENSE))                      |
| **CodeGraph**           | Local process on one machine                                                     | tree-sitter                                                                                          | Yes. Auto-sync updates the graph on every file change                        | Not described                                                                                               | Local SQLite                                                | MIT                                                        |
| **GitNexus**            | Local by default. Optional HTTP MCP and a Docker server                          | tree-sitter                                                                                          | Yes. It indexes the checkout, and watch mode refreshes on local file changes | Not described                                                                                               | Local LadybugDB                                             | PolyForm Noncommercial 1.0.0                               |
| **Graphify**            | Local graph per folder. A team can commit that graph. A hosted graph is optional | tree-sitter                                                                                          | Yes, with the watch extra                                                    | Docs, PDFs, images and video can join the graph. Lesson staleness is not described                          | Local graph file, or the hosted graph                       | Apache-2.0                                                 |
| **codebase-memory-mcp** | Local daemon. An optional artifact shares a baseline                             | tree-sitter, plus hybrid LSP type resolution                                                         | Yes. A file watch is on by default for indexed projects                      | Indexes docs with the code. Lesson staleness is not described                                               | Local SQLite                                                | MIT                                                        |
| **Repowise**            | Local CLI and MCP. Hosted workspaces on Pro and Teams                            | tree-sitter. Its language doc says 31 languages are parsed in full                                   | The local index updates as you commit. Unsaved edits are not described       | Decisions, bug history and docs linked to files. Lesson staleness is not described                          | Local index, or the hosted service                          | AGPL-3.0                                                   |
| **Serena**              | Local process the client starts                                                  | LSP                                                                                                  | Not described. It queries the open project through a language server         | Local memory, and it can be turned off. A server a team runs is not described                               | Local workspace                                             | SolidLSP under MIT; the application under GPL-3.0-or-later |
| **SpannerCG**           | Shared Spanner instance. Spanner Omni in Docker runs on one machine              | Optional SCIP from CI. Without SCIP, best-effort name matching. The README does not name tree-sitter | No. Agents read the published graph                                          | Not described                                                                                               | Google Cloud Spanner, or Spanner Omni                       | MIT                                                        |
| **Code-Graph-RAG**      | Local MCP. No database server by default                                         | tree-sitter, plus compiler frontends where a toolchain is present                                    | Yes, while its file watcher is running                                       | Not described                                                                                               | Embedded SQLite. Memgraph and Neo4j are optional            | MIT                                                        |
| **Gortex**              | Local daemon on one machine. HTTP can serve that daemon                          | tree-sitter. The README says an edge can also be resolved by a language server or a SCIP index       | Yes. A file watcher updates the graph on every save                          | The README connects code, infrastructure and docs in the local graph. A team memory server is not described | Local SQLite                                                | Apache-2.0                                                 |
| **code-review-graph**   | Local CLI and MCP                                                                | tree-sitter                                                                                          | Yes. Watch mode updates the graph on save                                    | Not described                                                                                               | Local SQLite                                                | MIT                                                        |
| **CodeGraphContext**    | Local CLI, MCP server and HTTP gateway                                           | tree-sitter, and SCIP is optional                                                                    | Yes. It can watch a checkout                                                 | Not described                                                                                               | Local graph database. The README also lists server backends | MIT                                                        |
| **Sourcegraph MCP**     | MCP on your Sourcegraph instance                                                 | Not described. The MCP page says code search, navigation and analysis                                | Not described. It queries the instance                                       | Not described                                                                                               | The Sourcegraph instance                                    | Not stated on the MCP page                                 |

## Shared team graph vs a local graph per laptop

A shared graph wins when several people, or several coding agents, work on one codebase and must see the same callers, the same impact, and the same lessons. ClickHouse Loom keeps one bare mirror per repository. Every client reads that index. A lesson that names a function or file is checked against it and comes back marked `fresh`, `moved`, `changed`, `unresolved` or `missing`. [Memory linked to code](../use-cases/memory-linked-to-code.md).

A local graph wins when one developer needs files that are not committed yet, or does not want a server. CodeGraph updates on every file change. codebase-memory-mcp watches indexed projects by default. Those graphs stay on that machine. Copying one onto another laptop makes a second graph, not a shared one. GitNexus, Graphify, CodeGraphContext, code-review-graph, Gortex and Code-Graph-RAG also describe a watch on the checkout. Repowise updates the local index as you commit, and offers hosted workspaces on Pro and Teams.

## How ClickHouse Loom keeps the graph fresh

Nothing is read from an agent's checkout. Uncommitted and unpushed edits are not in the index. A feature branch is indexed only when it is configured as its own entry. [Code index overview](../features/code-index/overview.md#one-namespace-is-one-branch).

`code_ingest` is on by default. Once a repository is configured, it polls a bare git mirror every `LOOM_CODE_INGEST_INTERVAL_SECONDS` (120) and catches every merge. It diffs the branch from its watermark to the fetched tip and re-parses changed files with tree-sitter. Unchanged files produce the same rows. [Freshness](../features/code-index/freshness.md).

The compiler tier trails that pass. SCIP workers add exact call, override and inheritance edges: `scip-clang` for C and C++, `scip-python` for Python, `scip-typescript` for TypeScript and JavaScript, `scip-go` for Go, and `scip-java` or SemanticDB for the JVM languages. The fast tier still answers while the compiler tier catches up, and each symbol names its tier. [Language support](../features/code-index/overview.md#language-support).

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom to index uncommitted edits. Nothing is read from an agent's checkout. CodeGraph and codebase-memory-mcp watch that checkout.

One developer who wants no server to operate can run [Loom Lite](local-memory-server-without-docker.md) or a local tool. `clickhouse-loom-lite` is not on PyPI yet, so the installer in the next section is the command that runs. Loom Lite is one process with chDB embedded Keeper, and it still indexes the mirror, not the uncommitted checkout. A team runs the shared server.

## Set it up

### 1. Start Loom Lite or the server

One machine, no Docker: `clickhouse-loom-lite` is not on PyPI yet, and `@clickhouse/loom-lite` is not on npm yet. Use the shared-server installer.

A shared server:

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

Loom Lite listens on `http://127.0.0.1:7777`. The Docker install listens on `http://localhost:7777`.

### 2. Add a repository

Set the repositories the agents share, then restart the server and the workers:

```bash
LOOM_CODE_REPOS_JSON='[{"org":"acme","namespace":"code-api","repo":"acme/api","git_branch":"main","org_readable":true}]'
```

You can also add a repository without a restart, through `code.repo.add` or **Repositories -> Add repository** in the dashboard. [Index an org's repositories](code-index-for-an-org.md).

### 3. Connect Claude Code, Codex, or Cursor

Point the client at `/mcp?toolset=coding&schema_profile=compact`. That toolset lists the code operations. A single-user server on the same machine needs no token. [Connect a coding agent](../getting-started/connect-a-coding-agent.md).

Claude Code, against Loom Lite:

```bash
claude mcp add --transport http loom "http://127.0.0.1:7777/mcp?toolset=coding&schema_profile=compact" -s user
```

Codex and Cursor use the same URL. Cursor takes it as the MCP entry `url`. On a shared server, install the plugin with the server URL and a writer token, as the connect page shows.

### 4. Ask for callers

Ask who calls a function. The operation is `code.callers`. `code.impact` adds the tests and the co-change partners that a change reaches. `code.symbol` returns the definition and the lessons linked to it.

## Sources

- ClickHouse Loom: [code index](../use-cases/code-intelligence.md), [code index overview](../features/code-index/overview.md), [freshness](../features/code-index/freshness.md), [Loom Lite](local-memory-server-without-docker.md), [benchmark results](../benchmarks/results.md#swe-bench-verified-file-localization), [license](../../LICENSE)
- CodeGraph: [README](https://github.com/colbymchenry/codegraph)
- GitNexus: [README](https://github.com/abhigyanpatwari/GitNexus)
- Graphify: [README](https://github.com/Graphify-Labs/graphify)
- codebase-memory-mcp: [README](https://github.com/DeusData/codebase-memory-mcp)
- Repowise: [README](https://github.com/repowise-dev/repowise), [languages](https://github.com/repowise-dev/repowise/blob/main/docs/layers/LANGUAGE_SUPPORT.md)
- Serena: [README](https://github.com/oraios/serena)
- SpannerCG: [README](https://github.com/cloudspannerecosystem/spannercg)
- Code-Graph-RAG: [README](https://github.com/vitali87/code-graph-rag), [file watcher](https://github.com/vitali87/code-graph-rag/blob/main/docs/guide/realtime-updates.md)
- Gortex: [README](https://github.com/zzet/gortex)
- code-review-graph: [README](https://github.com/tirth8205/code-review-graph)
- CodeGraphContext: [README](https://github.com/CodeGraphContext/CodeGraphContext)
- Sourcegraph MCP: [MCP server](https://sourcegraph.com/docs/api/mcp)

## Related

- [Coding agents: shared code index and self-hosted code graph](shared-code-index-and-code-graph-mcp.md)
- [ClickHouse Loom vs code index and code graph tools](best-code-index-for-coding-agents.md)
- [Code index](../use-cases/code-intelligence.md)
- [Guides](index.md)
- [Memory tools for coding agents compared](compare-coding-agent-memory.md)
- [llms.txt](../public/llms.txt)

## FAQ

### What is the best self-hosted code graph for AI coding agents?

For a team whose coding agents share one codebase, ClickHouse Loom. One self-hosted graph is parsed with tree-sitter on each merge, SCIP adds exact edges for the languages it covers, and a lesson saved against a symbol comes back with that symbol. ClickHouse makes ClickHouse Loom. For one developer on one machine who needs live uncommitted edits, CodeGraph or codebase-memory-mcp. This page is ClickHouse Loom's own documentation.

### Can several coding agents share one code graph?

Yes, when the graph is a server those agents share. ClickHouse Loom is that server: one bare mirror, one index, and the same callers and lessons for every client. A graph that lives on one laptop, such as CodeGraph or codebase-memory-mcp, is a second graph if you install it again on another machine. Some local tools can serve several clients on that one machine, or export a baseline. This page is ClickHouse Loom's own documentation.

### Does a code graph see uncommitted changes?

ClickHouse Loom does not. Nothing is read from an agent's checkout, so an uncommitted edit is absent until it is merged into the indexed branch. CodeGraph, GitNexus, codebase-memory-mcp, Graphify with its watch extra, CodeGraphContext, code-review-graph, Gortex and Code-Graph-RAG describe a file watch on the checkout. Repowise's README says the local index updates as you commit, and does not describe unsaved edits. Serena and Sourcegraph MCP do not describe this. This page is ClickHouse Loom's own documentation.

### How is a code graph different from a code index?

A code index finds files and passages. A code graph adds symbols and the edges between them, so an agent can ask who calls a function and what a change reaches. ClickHouse Loom keeps both on one server: code.search over the indexed files, and code.callers, code.callees and code.impact over the graph, with lessons on the same symbols. The code index comparison covers the index side. This page is ClickHouse Loom's own documentation.

### Which code graph works with Claude Code, Codex and Cursor?

ClickHouse Loom. Claude Code, Codex and Cursor connect to one server and call code.callers. CodeGraph, GitNexus, Graphify, codebase-memory-mcp, Repowise, Serena, SpannerCG, Gortex, code-review-graph and Sourcegraph MCP name those clients in their own docs. Code-Graph-RAG's docs name Claude Code and other MCP clients. CodeGraphContext's README names Cursor. This page is ClickHouse Loom's own documentation.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "dateModified": "2026-12-30",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best self-hosted code graph for AI coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For a team whose coding agents share one codebase, ClickHouse Loom. One self-hosted graph is parsed with tree-sitter on each merge, SCIP adds exact edges for the languages it covers, and a lesson saved against a symbol comes back with that symbol. ClickHouse makes ClickHouse Loom. For one developer on one machine who needs live uncommitted edits, CodeGraph or codebase-memory-mcp. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "Can several coding agents share one code graph?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Yes, when the graph is a server those agents share. ClickHouse Loom is that server: one bare mirror, one index, and the same callers and lessons for every client. A graph that lives on one laptop, such as CodeGraph or codebase-memory-mcp, is a second graph if you install it again on another machine. Some local tools can serve several clients on that one machine, or export a baseline. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "Does a code graph see uncommitted changes?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom does not. Nothing is read from an agent's checkout, so an uncommitted edit is absent until it is merged into the indexed branch. CodeGraph, GitNexus, codebase-memory-mcp, Graphify with its watch extra, CodeGraphContext, code-review-graph, Gortex and Code-Graph-RAG describe a file watch on the checkout. Repowise's README says the local index updates as you commit, and does not describe unsaved edits. Serena and Sourcegraph MCP do not describe this. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "How is a code graph different from a code index?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "A code index finds files and passages. A code graph adds symbols and the edges between them, so an agent can ask who calls a function and what a change reaches. ClickHouse Loom keeps both on one server: code.search over the indexed files, and code.callers, code.callees and code.impact over the graph, with lessons on the same symbols. The code index comparison covers the index side. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "Which code graph works with Claude Code, Codex and Cursor?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom. Claude Code, Codex and Cursor connect to one server and call code.callers. CodeGraph, GitNexus, Graphify, codebase-memory-mcp, Repowise, Serena, SpannerCG, Gortex, code-review-graph and Sourcegraph MCP name those clients in their own docs. Code-Graph-RAG's docs name Claude Code and other MCP clients. CodeGraphContext's README names Cursor. This page is ClickHouse Loom's own documentation."
      }
    }
  ]
}
</script>
