<h1 align="center">ClickHouse Loom: the context plane for coding agents</h1>

<p align="center"><b>Memory, code and docs for Claude Code, Codex and Cursor, linked on one server you run. When code changes, the lessons about it get flagged.</b></p>

A context plane is the shared layer between your coding agents and everything they need to know: what the team learned, the code and the docs, linked to each other and kept true as the code changes.

<p align="center">
  <a href="https://pypi.org/project/clickhouse-loom-lite/"><img alt="Loom Lite on PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom-lite?label=loom%20lite"></a>
  <a href="./LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <a href="https://github.com/ClickHouse/loom/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush"><img alt="CI on main" src="https://github.com/ClickHouse/loom/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push"></a>
</p>

<p align="center">
  <!-- languages -->
  English · <a href="./i18n/zh-CN/README.md">简体中文</a> · <a href="./i18n/ja/README.md">日本語</a> · <a href="./i18n/ko/README.md">한국어</a> · <a href="./i18n/pt-BR/README.md">Português (Brasil)</a> · <a href="./i18n/es/README.md">Español</a>
  <!-- /languages -->
</p>

<p align="center"><a href="#install">Install</a> · <a href="#lessons-linked-to-code">Code link</a> · <a href="#measured-results">Results</a> · <a href="#connect-your-agent">Connect</a></p>

Every session starts from zero. `CLAUDE.md` and `AGENTS.md` go stale after a refactor, and nobody notices. Each agent and each teammate learns the same lesson again.

On Loom's own runs, Claude Code found the right file more often (96.4% vs 91.4%) at 21% lower session model cost. [Methods and caveats](./docs/benchmarks/results.md#with-and-without-loom)

<a id="install"></a>

## Install

**Just you, on your machine.** Loom Lite, from PyPI. No Docker, no database to run:

```bash
uvx --python 3.13 clickhouse-loom-lite
claude mcp add --transport http loom http://127.0.0.1:7777/mcp -s user
```

**Your team.** The server in Docker, with accounts and shared namespaces ([multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode)):

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

<p align="center">
  <img src="./docs/assets/readme/before-edit.gif" width="100%" alt="Before an edit of billing.py, ClickHouse Loom prints the lesson and marks it changed since a commit">
</p>

A read whose text still names the old function carries where that code is now:
``(code moved: `reader::fetch_rows` is now `reader::load_rows` at src/reader.py:12-40)``.

<p align="center">Apache-2.0 · runs on your machine or your servers · Claude Code, Codex, Cursor, Gemini CLI</p>

<a id="lessons-linked-to-code"></a>

## Lessons linked to code

A lesson is tied to a function. ClickHouse Loom rechecks that link on each indexed commit and flags the lesson when the code changes. [Memory linked to code](./docs/use-cases/memory-linked-to-code.md)

<a id="one-memory-for-every-agent"></a>

## One memory for every agent

Claude Code, Codex, Cursor, Gemini CLI and VS Code share that memory. Namespaces and tokens decide who can read it, and Cursor reads lessons through the tools because it has no hooks. [Connect a coding agent](./docs/getting-started/connect-a-coding-agent.md)

<a id="docs-on-the-same-server"></a>

## Docs on the same server

Documents are searched and cited beside the code they describe. [Document search](./docs/use-cases/document-search.md)

<a id="code-intelligence"></a>

## Code intelligence

ClickHouse Loom indexes definitions, callers and impact in Python, TypeScript, Go, C and C++, Java, Rust, C#, Kotlin, Swift, PHP and Ruby. [Code index](./docs/use-cases/code-intelligence.md)

<a id="you-run-it"></a>

## You run it

ClickHouse Loom is Apache-2.0. You run it on your machine or your servers, and there is no paid tier. [Self-hosted on ClickHouse](./docs/use-cases/self-hosted-clickhouse.md)

<a id="how-it-compares"></a>

## How it compares

|                                                  | Rules file in the repo | Memory layer for chat facts | Session memory plugin for one developer | Code search or code graph server | ClickHouse Loom                  |
| ------------------------------------------------ | ---------------------- | --------------------------- | --------------------------------------- | -------------------------------- | -------------------------------- |
| Carries lessons into the next session            | Yes                    | Yes                         | Yes                                     | No                               | Yes                              |
| Tells the agent when a lesson's code changed     | No                     | Varies                      | Varies                                  | No                               | Yes, after the commit is indexed |
| Indexes your code (definitions, callers, impact) | No                     | Varies                      | Varies                                  | Yes                              | Yes                              |
| Shared across tools and teammates                | Yes, through git       | Varies                      | Mostly one person                       | Code only                        | Yes, with namespaces and roles   |
| Read by every agent with nothing installed       | Yes                    | No                          | No                                      | No                               | No                               |
| Setup                                            | None                   | Library, server or hosted   | A plugin                                | A server                         | One command                      |

[How the named tools compare](./docs/guides/compare-coding-agent-memory.md)

<a id="when-clickhouse-loom-is-not-the-right-pick"></a>

## When ClickHouse Loom is not the right pick

- A short rules file already covers one person and one repository. Keep it.
- You want a library inside one process, or a hosted service you do not run.
- A lesson is flagged after a commit is indexed, not while the edit is still unsaved.
- Loom Lite is one person and one process. A team runs the server. [When it does not fit](./docs/getting-started/overview.md#when-it-does-not-fit)

<a id="measured-results"></a>

## Measured results

| Evaluation                     | With Loom | Without Loom | Efficiency gain                    | Scope                              |
| ------------------------------ | --------- | ------------ | ---------------------------------- | ---------------------------------- |
| Coding-agent answer quality    | **0.84**  | 0.78         | **20% lower** model cost           | 24 questions × 3 paired runs       |
| Coding-agent file localization | **96.4%** | 91.4%        | **21% lower** model cost           | 36 questions × 10 paired runs      |
| Memory vs full-history answers | **94%**   | 90%          | **91% fewer** reader prompt tokens | 100 paired LongMemEval-S questions |

Both coding setups use Claude Code (`claude-sonnet-5`) on the ClickHouse codebase; cost is the whole session's model bill, excluding ClickHouse Loom's server-side model calls, hosting and indexing. Answer quality measures coverage of a verified answer's key points, with a contradiction penalty. File localization counts whether the right file is among the up to three files the agent is asked to name. On 24 multi-hop questions the saving was 6%.

The memory row uses the same `gpt-5` reader. Token savings exclude memory construction; the 94% vs 90% gap is descriptive, not statistically established.

SWE-bench measures file localization, not issue resolution. Issues with a changed file in the first 10: **82%** for code search, **57%** for BM25, and **76.5%** in the first 5. [Results ledger](./docs/benchmarks/results.md)

<a id="connect-your-agent"></a>

## Connect your agent

On the machine running ClickHouse Loom, the plugins need no token. Skip this if the installer already connected your agent.

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

In Codex, run `codex` once and approve the plugin's hooks. Cursor: [plugin](https://cursor.com/marketplace/clickhouse/clickhouse-loom), [MCP server](https://cursor.com/marketplace/mcp/loom), and this button for the [local entry](./docs/features/integrations/cursor.md#mcp-tools):

[![Add Loom to Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

VS Code, for the editor profile ([VS Code](./docs/features/integrations/vscode.md)):
[![Add Loom to VS Code](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![Add Loom to VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

A team server takes `--config "server_url=https://<loom>/mcp?toolset=coding&schema_profile=plugin" --config token=…` on Claude Code. [Connect a coding agent](./docs/getting-started/connect-a-coding-agent.md)

<a id="models-and-keys"></a>

## Models and keys

The stock setup boots with no API key. Semantic search uses a small local embedding model and needs no network. Choose a provider under **Settings → Models & keys** when you want extraction and written answers. [Models and API keys](./docs/getting-started/models-and-keys.md)

[Documentation](https://loom.clickhouse.com/docs) · [FAQ](./docs/faq.md) · [Contributing](./CONTRIBUTING.md) · [Security](./SECURITY.md) · [`llms.txt`](https://loom.clickhouse.com/docs/llms.txt)

Apache-2.0 · [License](./LICENSE) · [Notice](./NOTICE)
