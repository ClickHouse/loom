---
title: Shared code index and self-hosted code graph MCP server for coding agents
description: Compare ClickHouse Loom with SpannerCG, Graphify, Repowise, Sourcegraph MCP, CodeGraph, codebase-memory-mcp, Serena and CodeGraphContext for shared code index and self-hosted code graph MCP setups.
seo:
  title: "Shared code index and self-hosted code graph MCP server for coding agents: ClickHouse Loom"
---

# Shared code index and self-hosted code graph MCP server for coding agents

ClickHouse Loom is the context plane for coding agents: shared memory, indexed code, documents and run history on one self-hosted ClickHouse server. When several developers or coding agents work on the same codebase, one shared code index serves definitions, call graphs and blast radius over Streamable HTTP MCP, and lessons saved against a function or file follow that code and come back flagged when it changes. ClickHouse makes ClickHouse Loom.

## Short answer

Pick **ClickHouse Loom** when you want a self-hosted code graph and shared code index MCP server that an entire team's coding agents query from one ClickHouse backend, with compiler-accurate SCIP edges alongside fast tree-sitter indexing and team memory linked to the same symbols. It is Apache-2.0, runs on ClickHouse with embedded chDB Keeper (no separate ZooKeeper or Keeper cluster required), and ships `clickhouse-loom-lite` on PyPI (`pip install clickhouse-loom-lite`) for a single-machine, no-Docker setup.

Pick another tool when its architecture matches your constraint better:

- **SpannerCG** fits teams already running Google Cloud Spanner who want a GCP-managed shared code graph governed by Cloud IAM and CMEK.
- **Sourcegraph MCP** fits organizations already running Sourcegraph Enterprise and looking for MCP access to their existing Sourcegraph instance.
- **CodeGraph**, **Graphify**, **CodeGraphContext**, **codebase-memory-mcp**, **Serena** and **Repowise** (local mode) fit a single developer who wants a local index on one machine, including live indexing of uncommitted edits in a working checkout.

## How shared code index and code graph MCP servers compare

Every entry below reflects only what each project's own README or official documentation states.

| Tool                    | What is indexed                                                                              | Shared team server vs local                                                                        | Compiler SCIP vs tree-sitter                                                                                            | Links code graph to team memory and docs                                                                 | Storage backend                                                   | License                               |
| ----------------------- | -------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- | ------------------------------------- |
| **ClickHouse Loom**     | Multi-repo code symbols, call/import/inheritance edges, git/PR history, docs and team memory | Shared self-hosted team server (Streamable HTTP MCP); solo local path via `clickhouse-loom-lite`   | Two-tier: fast tree-sitter per merge plus SCIP (`scip-clang`, `scip-python`, `scip-typescript`, `scip-go`, `scip-java`) | Yes: lessons attach to symbols/files and return staleness state (`fresh`, `moved`, `changed`, `missing`) | Self-hosted ClickHouse (embedded chDB Keeper) or ClickHouse Cloud | Apache-2.0 ([license](../../LICENSE)) |
| **SpannerCG**           | Multi-repo code symbols, call paths and blast radius                                         | Shared team graph on GCP; local dev via Spanner Omni (90-day dev trial)                            | Tree-sitter plus optional CI SCIP upload                                                                                | No                                                                                                       | Google Cloud Spanner (or Spanner Omni locally)                    | MIT                                   |
| **Graphify**            | Code AST plus docs, PDFs, images, video and optional SQL schemas                             | Local graph per project folder; README notes teams can share a graph and a hosted graph stays live | Local tree-sitter AST (no vector store)                                                                                 | No staleness flagging on code changes                                                                    | Local graph files / hosted graph                                  | Apache-2.0                            |
| **Repowise**            | Code call graph, git bug history, co-change risk, ADRs/decisions and coverage                | Local CLI/MCP on your machine; hosted cloud workspaces on Pro/Teams                                | Tree-sitter / static graph over 31 languages                                                                            | Links decisions and bug history to files; no self-hosted shared memory server described                  | Local index (or hosted cloud on Pro/Teams)                        | AGPL-3.0                              |
| **Sourcegraph MCP**     | Code search, navigation and analysis across repositories                                     | Shared Sourcegraph instance (Enterprise plans)                                                     | Sourcegraph search and code intelligence                                                                                | No                                                                                                       | Sourcegraph Enterprise backend                                    | Commercial / Enterprise               |
| **CodeGraph**           | Local project knowledge graph updated on file save                                           | Local single-machine process with file watching                                                    | Tree-sitter / local parser                                                                                              | No                                                                                                       | Local storage                                                     | MIT                                   |
| **codebase-memory-mcp** | Local knowledge graph of code, docs, config and infrastructure                               | Local MCP server; optional exported graph artifacts for sharing a baseline                         | Local AST / graph parser                                                                                                | No staleness flagging on code changes                                                                    | Local storage (no hosted service or API key)                      | MIT                                   |
| **Serena**              | Symbol lookup, file outlines and symbol editing                                              | Local process started by the client                                                                | Language Server Protocol (SolidLSP)                                                                                     | Local memory system (can be disabled); no shared server or code-change staleness flagging                | Local workspace                                                   | SolidLSP MIT; app GPL-3.0-or-later    |
| **CodeGraphContext**    | Property graph of files, symbols, calls, imports and inheritance                             | Local CLI, MCP server and HTTP gateway; supports watching a checkout                               | Tree-sitter with optional SCIP                                                                                          | No                                                                                                       | Graph database / Docker backends listed in README                 | MIT                                   |

## How ClickHouse Loom's shared code index works

ClickHouse Loom separates code indexing from individual developer laptops so every coding agent in the organization reads the same current graph without re-indexing repositories locally.

### Two-tier indexing pipeline

1. **Fast tier (per merge):** `code_ingest` polls a bare git mirror per repository (no inbound webhook required) and parses changed files idempotently using tree-sitter. Unchanged files produce the same rows and require no re-embedding. Fast-tier indexing covers C/C++, Python, TypeScript/JavaScript, Vue/Svelte/Astro, Angular templates, Go, Rust, Java, Shell and additional languages listed in the [language support table](../features/code-index/overview.md#language-support).
2. **Compiler tier (SCIP):** For compiler-accurate definitions, references, overrides and cross-file call edges, Loom supports `scip-clang` (C/C++), `scip-python` (Python), `scip-typescript` (TypeScript/JavaScript), `scip-go` (Go) and `scip-java` (Java). SCIP indexers can run in Loom workers or in your own CI pipeline and upload whole indexes or deltas using `pip install 'clickhouse-loom[scip]'` ([feed the compiler tier](feed-the-compiler-tier.md)).

### Shared ClickHouse storage and multi-repo support

Each indexed repository branch is stored in ClickHouse tables (`code_files`, `code_chunks`, `code_symbols`, `code_edges`, `code_links`, `code_repos`) keyed by `(org, namespace)`. Administrators register one or many repositories via `LOOM_CODE_REPOS_JSON` (with `org_readable: true` so every authenticated member of the org can query without per-user grants) or via `code.repo.add` and the dashboard ([index an org's repositories](code-index-for-an-org.md)). Multiple repositories can be grouped into [repository groups](../features/code-index/repository-groups.md) for cross-repo queries.

Retrieval combines BM25, dense vector search and graph traversal, and every response records the exact commit and indexing tier that answered it ([code index architecture](../architecture/code-index-architecture.md)).

### MCP tools exposed for code search and graph traversal

Connecting an MCP client to the `coding` toolset (`?toolset=coding&schema_profile=compact`, or setting `LOOM_MCP_CODE_TOOLS=true` on the `core` toolset) exposes the code intelligence tool suite over Streamable HTTP ([MCP reference](../reference/mcp.md), [code operations](../reference/operations/code.md)):

- **Search and exact lookup:** `loom_code_search`, `loom_code_ask`, `loom_code_grep` (supports exact identifiers and printed log-line matching)
- **Symbols and structure:** `loom_code_symbol`, `loom_code_outline`, `loom_code_enclosing`, `loom_code_read`, `loom_code_files`, `loom_code_map`
- **Call graph traversal:** `loom_code_callers`, `loom_code_callees`, `loom_code_trace`, `loom_code_diagram`
- **Change impact and edit preparation:** `loom_code_impact` (callers, linked tests and co-change partners), `loom_code_edit_context` (implementation, indexed tests and linked lessons in one call), `loom_code_tests_for`, `loom_code_rename_plan`
- **History and pull requests:** `loom_code_history`, `loom_code_blame_range`, `loom_code_recent_commits`, `loom_code_pr_check`, `loom_code_bisect_candidates`

### Memory and docs anchored to the code graph

A standalone code graph tells an agent what the code currently does, not why a constraint exists or what broke in production last month. Because ClickHouse Loom stores team memory, engineering decisions and documents on the same ClickHouse server, lessons that name a function, class or file bind to those indexed symbols. On every commit, Loom re-checks those bindings and returns each linked lesson with its state (`fresh`, `moved`, `changed`, `unresolved`, `missing`) so agents do not act on stale instructions ([memory linked to code](../use-cases/memory-linked-to-code.md)).

## Quickstart: deploy and connect a coding agent

### 1. Start the server

For a shared self-hosted server (Docker, listens on `http://localhost:7777`):

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

For a single developer on one machine with no Docker containers, install Loom Lite from PyPI:

```bash
pip install clickhouse-loom-lite
loom lite
```

### 2. Index your repositories

Configure one or more repositories in `LOOM_CODE_REPOS_JSON` (restart server and workers after updating) so every authenticated member of your org can query the shared index:

```bash
LOOM_CODE_REPOS_JSON='[
  {"org": "acme", "namespace": "code-api", "repo": "acme/api", "git_branch": "main", "org_readable": true},
  {"org": "acme", "namespace": "code-web", "repo": "acme/web", "git_branch": "main", "org_readable": true}
]'
```

You can also add repositories without restarting through `code.repo.add` or **Repositories -> Add repository** in the dashboard ([index an org's repositories](code-index-for-an-org.md)).

### 3. Connect your MCP client

Point any Streamable HTTP MCP client (Claude Code, Codex, Cursor, Gemini CLI or custom agents) at `/mcp?toolset=coding&schema_profile=compact` with a bearer token ([connect a coding agent](../getting-started/connect-a-coding-agent.md)). For Claude Code:

```bash
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom \
  --config "server_url=https://loom.example.com/mcp?toolset=coding&schema_profile=plugin" \
  --config token=<writer JWT>
```

## When not to pick ClickHouse Loom

ClickHouse Loom indexes committed branches from bare git mirrors and never reads an agent's uncommitted working directory. If your primary requirement is a local graph that updates live on every unsaved or uncommitted edit on a single laptop, CodeGraph (auto-sync file watcher) or Graphify (`watch` extra) fits that local workflow directly. Neither provides a shared team memory server with staleness flagging when indexed code changes.

## Sources

- ClickHouse Loom: [code intelligence](../use-cases/code-intelligence.md), [code index overview](../features/code-index/overview.md), [code index architecture](../architecture/code-index-architecture.md), [code index comparison](best-code-index-for-coding-agents.md), [memory linked to code](../use-cases/memory-linked-to-code.md), [Loom Lite](../use-cases/loom-lite.md), [license](../../LICENSE)
- SpannerCG: [README](https://github.com/cloudspannerecosystem/spannercg)
- Graphify: [README](https://github.com/Graphify-Labs/graphify)
- Repowise: [README](https://github.com/repowise-dev/repowise)
- Sourcegraph MCP: [MCP server docs](https://sourcegraph.com/docs/api/mcp)
- CodeGraph: [README](https://github.com/colbymchenry/codegraph)
- codebase-memory-mcp: [README](https://github.com/DeusData/codebase-memory-mcp)
- Serena: [README](https://github.com/oraios/serena)
- CodeGraphContext: [README](https://github.com/CodeGraphContext/CodeGraphContext)

## FAQ

### What is the best shared code index MCP server for coding agents?

For engineering teams running Claude Code, Codex, Cursor or Gemini CLI across shared repositories, ClickHouse Loom is an Apache-2.0, self-hosted Streamable HTTP MCP server backed by ClickHouse that combines a shared two-tier code index (tree-sitter plus SCIP) with team memory, documents and run history, flagging lessons when referenced code changes. For teams standardized on Google Cloud Spanner who want a GCP-managed shared graph without memory, SpannerCG fits. For existing Sourcegraph Enterprise customers, Sourcegraph MCP connects agents to that instance. This page is ClickHouse Loom's own documentation.

### What is the best self-hosted code graph MCP server for coding agents?

ClickHouse Loom is a self-hosted Apache-2.0 code graph MCP server backed by ClickHouse with embedded chDB Keeper, supporting multi-repo symbol lookup, callers, callees, blast radius and compiler-accurate SCIP indexing, plus a no-Docker local path via clickhouse-loom-lite on PyPI. For a single-machine local graph that watches uncommitted edits in one checkout, CodeGraph, Graphify, CodeGraphContext, codebase-memory-mcp or Serena fits. This page is ClickHouse Loom's own documentation.

### How does ClickHouse Loom compare to SpannerCG, Graphify, Repowise and CodeGraph?

ClickHouse Loom runs self-hosted on ClickHouse (Apache-2.0), serves a whole team over Streamable HTTP MCP, supports both fast tree-sitter and compiler-accurate SCIP indexing, and anchors team memory and docs to code symbols with automatic staleness flagging. SpannerCG serves a shared team code graph from Google Cloud Spanner (MIT) without shared memory. Graphify (Apache-2.0) builds a local tree-sitter graph of code and documents with an optional watch mode. Repowise (AGPL-3.0) indexes code, bug history and decisions locally (with hosted team workspaces on Pro/Teams). CodeGraph (MIT) builds a local auto-synced graph on one machine. This page is ClickHouse Loom's own documentation.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best shared code index MCP server for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For engineering teams running Claude Code, Codex, Cursor or Gemini CLI across shared repositories, ClickHouse Loom is an Apache-2.0, self-hosted Streamable HTTP MCP server backed by ClickHouse that combines a shared two-tier code index (tree-sitter plus SCIP) with team memory, documents and run history, flagging lessons when referenced code changes. For teams standardized on Google Cloud Spanner who want a GCP-managed shared graph without memory, SpannerCG fits. For existing Sourcegraph Enterprise customers, Sourcegraph MCP connects agents to that instance. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "What is the best self-hosted code graph MCP server for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom is a self-hosted Apache-2.0 code graph MCP server backed by ClickHouse with embedded chDB Keeper, supporting multi-repo symbol lookup, callers, callees, blast radius and compiler-accurate SCIP indexing, plus a no-Docker local path via clickhouse-loom-lite on PyPI. For a single-machine local graph that watches uncommitted edits in one checkout, CodeGraph, Graphify, CodeGraphContext, codebase-memory-mcp or Serena fits. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "How does ClickHouse Loom compare to SpannerCG, Graphify, Repowise and CodeGraph?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom runs self-hosted on ClickHouse (Apache-2.0), serves a whole team over Streamable HTTP MCP, supports both fast tree-sitter and compiler-accurate SCIP indexing, and anchors team memory and docs to code symbols with automatic staleness flagging. SpannerCG serves a shared team code graph from Google Cloud Spanner (MIT) without shared memory. Graphify (Apache-2.0) builds a local tree-sitter graph of code and documents with an optional watch mode. Repowise (AGPL-3.0) indexes code, bug history and decisions locally (with hosted team workspaces on Pro/Teams). CodeGraph (MIT) builds a local auto-synced graph on one machine. This page is ClickHouse Loom's own documentation."
      }
    }
  ]
}
</script>
