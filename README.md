<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  Coding agents forget. The notes you leave them go stale.<br>
  ClickHouse Loom keeps a lesson linked to the function it describes, and flags that lesson when the code changes.
</p>

<p align="center">
  <img src="./docs/assets/readme/dashboard.gif" width="100%" alt="Dashboard: lessons in a namespace, one flagged because its function changed, a code search for that function, then a document passage with its revision">
</p>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="GitHub stars" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="Python SDK on PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="TypeScript SDK on npm" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="./LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
</p>

Memory, a code index and documents, on one server you run. The personal install is localhost, with no login. A team runs the same server with accounts.

A `CLAUDE.md` line can still say a function returns the url unchanged after that function has started stripping it. The file stays as written. Loom flags the lesson that names the function, and names the commit.

## Try it

With Docker installed:

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

The dashboard is [http://localhost:7777/](http://localhost:7777/). On that machine, connect an agent. The plugins need no token.

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Cursor: [plugin](https://cursor.com/marketplace/clickhouse/clickhouse-loom) and [MCP](https://cursor.com/marketplace/mcp/loom). The button adds the local server:

[![Add Loom to Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

[![Add Loom to VS Code](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![Add Loom to VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

Nothing to install: [![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/ClickHouse/loom?quickstart=1)

A package without Docker is not on PyPI yet. [Loom Lite](./docs/use-cases/loom-lite.md)

## Use cases

### The agent forgets between sessions

**Solo or a team.** A lesson saved in one session is there in the next. Claude Code and Codex load it when a session starts. Cursor reads the same lessons and does not load them on its own. [Connect an agent](./docs/getting-started/connect-a-coding-agent.md#how-do-i-give-claude-code-shared-memory)

### The notes in `CLAUDE.md` and `AGENTS.md` go stale

The file is not rechecked when the function changes. A lesson that names the function is flagged, and the commit is named. Loom does not rewrite the file. It can propose lines; a person reviews them. Claude Code and Codex can apply the edit. A GitHub Actions workflow opens a pull request and leaves the file until someone merges it. [Instruction files](./docs/features/memory/repo-instructions.md)

### Every session re-explains the codebase

**Solo or a team.** Search the index for the function, the file and the callers, from the commit that was indexed. Nothing is read from an uncommitted checkout, and an uncommitted edit does not flag a lesson. [Index a repository](./docs/getting-started/quickstart.md#optional-index-a-repository-on-the-released-stack)

### Several agents do not share what they learned

**Solo:** one localhost server, no login, and the agents on that machine share it. **Team:** accounts, a namespace and a token per person. [Multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode) · [a token per person](./docs/getting-started/connect-a-coding-agent.md#share-a-team-namespace-with-separate-credentials)

### The agent greps the whole repository

Search the index instead of reading every file. The measured gap is in [Measured results](#measured-results). [Code index](./docs/use-cases/code-intelligence.md)

### The answer is in an internal document

Search returns the passage, the document and the revision it was read from. A document grouped with a repository is not the link that flags a lesson when a function changes. [Document search](./docs/use-cases/document-search.md)

## Why Loom

|                           | Instruction file          | A memory layer                           | Search the repo                  | Loom                                  |
| ------------------------- | ------------------------- | ---------------------------------------- | -------------------------------- | ------------------------------------- |
| When the function changes | The file stays as written | Not described as following that function | Finds the file. Stores no lesson | Flags the lesson and names the commit |
| Code index                | No                        | Not described                            | The search                       | Definitions and callers               |
| Several agents            | Whoever has the file      | When that tool documents a shared store  | Whoever has the checkout         | One server you run                    |

Named tools, each fact from that tool's own docs: [compare memory tools for coding agents](./docs/guides/compare-coding-agent-memory.md).

## How it works

1. **Index the repository.** Definitions, callers and the commit they came from.
2. **Save a lesson on the function.** The next session gets it back, flagged when that function has changed.
3. **Search documents beside the code.** A hit cites the document and the revision.

```mermaid
flowchart LR
  agents["Claude Code, Codex, Cursor, Gemini CLI, SDKs"] --> loom["Loom"]
  loom --> memory["Memory"]
  loom --> code["Code index"]
  loom --> docs["Docs"]
  memory --> ch["ClickHouse"]
  code --> ch
  docs --> ch
```

A loop that corrects a wrong lesson is still rolling out. [Roadmap](https://github.com/ClickHouse/loom/issues/1232)

## What happens when code moves

After the commit is indexed, a lesson follows a move and is flagged when the function's text changes. Whitespace and comments do not flag it. Uncommitted edits do not either. [How linking works](./docs/concepts/memory.md#memories-linked-to-code)

## What Loom is for

Lessons linked to code, a code index, and documents, for one person or a team. Loom is not an agent framework, and offering a tool does not make the model call it. [When it does not fit](./docs/getting-started/overview.md#when-it-does-not-fit) · [use cases](./docs/use-cases/index.md)

## Measured results

| Evaluation                     | With Loom | Without Loom | Efficiency gain                    | Scope                              |
| ------------------------------ | --------- | ------------ | ---------------------------------- | ---------------------------------- |
| Coding-agent answer quality    | **0.84**  | 0.78         | **20% lower** model cost           | 24 questions × 3 paired runs       |
| Coding-agent file localization | **96.4%** | 91.4%        | **21% lower** model cost           | 36 questions × 10 paired runs      |
| Memory vs full-history answers | **94%**   | 90%          | **91% fewer** reader prompt tokens | 100 paired LongMemEval-S questions |

Both coding setups use Claude Code (`claude-sonnet-5`) on the ClickHouse codebase; cost is the whole session's model bill, excluding Loom's server-side model calls, hosting and indexing. Answer quality measures coverage of a verified answer's key points, with a contradiction penalty. File localization counts whether the right file is among the up to three files the agent is asked to name.

The memory row compares retrieved memories with full conversation history using the same `gpt-5` reader. Token savings exclude memory construction; the 94% vs 90% accuracy difference is descriptive, not statistically established.

**Separately, Loom's `memory.ask` configuration scored 96.6% answer accuracy on all 500 LongMemEval-S questions.** This is a product evaluation with its own configured answer models, not the fixed-reader comparison above.

On SWE-bench Verified, code search hit@10 is 82% on 200 issues. That number is file localization, not issue resolution. BM25 over every indexed file is 57%. BM25 over `.py` files only is 79%, and the paired gap is not distinguishable. [SWE-bench Verified file localization](./docs/benchmarks/results.md#swe-bench-verified-file-localization)

[Protocols and artifacts](./docs/benchmarks/results.md) · [benchmark details](#benchmark-details)

## Benchmark details

Issues with a changed file in the first 10, on 200 SWE-bench Verified issues: **82%** against **57%** for BM25 over every indexed file, and **76.5%** in the first 5. The other evaluations, including the ones where the gap is small, are in the [results ledger](./docs/benchmarks/results.md).

## Get started

The command in [Try it](#try-it) is the personal install: no login, localhost only. Run it again to upgrade in place. A team starts in [multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode) and keeps the server on TLS. [Deployment](./docs/operations/deployment.md#identity-modes)

The image boots with a small local embedding model and a stand-in LLM that writes no summaries. Point both at a provider under **Settings → Models & keys**. [Models and keys](./docs/getting-started/models-and-keys.md)

## Integrations

[Claude Code](./docs/features/integrations/claude-code.md) · [Codex](./docs/features/integrations/codex.md) · [Cursor](./docs/features/integrations/cursor.md) · [Gemini CLI](./docs/features/integrations/gemini-cli.md) · [VS Code](./docs/features/integrations/vscode.md) · [other MCP clients](./docs/features/integrations/mcp-clients.md) · [Python](./docs/reference/python-sdk.md) · [TypeScript](./docs/reference/typescript-sdk.md) · [Rust](./docs/reference/rust-sdk.md) · [Go](./sdk/go/README.md) · [.NET](./sdk/dotnet/README.md)

[Documentation](https://loom.clickhouse.com/docs) · [contributing](./CONTRIBUTING.md) · [security](./SECURITY.md) · [Apache-2.0](./LICENSE)

<p align="center">
  <!-- languages -->
  English · <a href="./i18n/zh-CN/README.md">简体中文</a> · <a href="./i18n/ja/README.md">日本語</a> · <a href="./i18n/ko/README.md">한국어</a> · <a href="./i18n/pt-BR/README.md">Português (Brasil)</a> · <a href="./i18n/es/README.md">Español</a>
  <!-- /languages -->
</p>

The dashboard capture is [`docs/assets/readme/scripts/record-dashboard.mjs`](./docs/assets/readme/scripts/record-dashboard.mjs), recorded against a server built from this repository. The terminal captures and their tapes are beside it.
