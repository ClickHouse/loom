<h1 align="center">ClickHouse Loom</h1>

<p align="center"><b>Shared memory for coding agents that knows when your code changed.</b></p>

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

<p align="center"><a href="#install">Install</a> · <a href="#connect-your-agent">Connect</a> · <a href="#what-happens-when-the-code-changes">When code changes</a> · <a href="#measured-results">Results</a></p>

Coding agents start each session knowing nothing about your codebase. Notes go stale when the code is refactored, and nothing tells the agent. ClickHouse Loom links a lesson to the function or file it is about, shares it across Claude Code, Codex and Cursor, and flags it when that code changes.

In our tests on the ClickHouse codebase, Claude Code with Loom found the right file more often (96.4% vs 91.4%) at 21% lower model cost. [Measured results](#measured-results)

## Install

**Just you.** Loom Lite, from PyPI. No Docker, no database to run:

```bash
uvx --python 3.13 clickhouse-loom-lite
```

**Your team.** The server in Docker, with accounts and shared namespaces ([multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode)):

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

<p align="center">
  <img src="./docs/assets/readme/before-edit.gif" width="100%" alt="Before an edit of billing.py, Loom prints the lesson and marks it changed since a commit">
</p>

Both answer on http://localhost:7777. On that machine the plugins need no token, and the stock setup runs with no API key.

## What happens when the code changes

Before: the note still says `fetch_page()` returns the invoice URL unchanged.

After: the next Claude Code or Codex edit of `billing.py` is shown that lesson, marked changed since the commit. A changed lesson usually ranks below the next three results.

<details>
<summary>The line the agent sees</summary>
`billing/fetch-page-retries (its code changed since it was written, commit 2fb873d4db85: check before relying on it): fetch_page() returns the invoice URL unchanged.`
</details>

A rename is followed, and a read that still uses the old name says where the code is now. [Memory linked to code](./docs/use-cases/memory-linked-to-code.md)

## What you get

- The Claude Code and Codex plugins load a short primer at session start and write a session brief at compaction and at session end. [Trace and resume](./docs/guides/trace-and-resume.md)
- Loom indexes definitions, callers and impact in Python, TypeScript, Go, C and C++, Java, Rust, C#, Kotlin, Swift, PHP, Ruby and more. [Code index](./docs/use-cases/code-intelligence.md)
- Rules a person stated become proposed lines for `AGENTS.md` or `CLAUDE.md`, and Loom stops serving that memory once the default branch holds one. [Repository instruction files](./docs/features/memory/repo-instructions.md)
- Claude Code, Codex, Cursor, Gemini CLI and VS Code share that memory, and Cursor reads lessons through the tools because it has no hooks. [Connect a coding agent](./docs/getting-started/connect-a-coding-agent.md)
- Before an edit, the plugins say when another run is changing the same file or a symbol it calls. [Parallel coding agents](./docs/use-cases/parallel-coding-agents.md)
- `loom: off-record` keeps the rest of the session out of Loom, and `loom: no-recall` answers one prompt with no recall and no file context. [Off the record](./docs/features/integrations/claude-code.md#off-the-record)
- With capture review on, memories learned from sessions wait until you keep them. [Capture review](./docs/features/integrations/claude-code.md#capture-review)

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

## When Loom is not the right pick

- A short rules file already covers one person and one repository. Keep it.
- You want a library inside one process, or a hosted service you do not run: Loom is a server you run.
- A lesson is flagged after a commit is indexed, not while the edit is still unsaved.
- Loom Lite is one person and one process. A team runs the Docker server. [When Loom does not fit](./docs/getting-started/overview.md#when-it-does-not-fit)

## Measured results

| Evaluation                     | With Loom | Without Loom | Efficiency gain                    | Scope                              |
| ------------------------------ | --------- | ------------ | ---------------------------------- | ---------------------------------- |
| Coding-agent answer quality    | **0.84**  | 0.78         | **20% lower** model cost           | 24 questions × 3 paired runs       |
| Coding-agent file localization | **96.4%** | 91.4%        | **21% lower** model cost           | 36 questions × 10 paired runs      |
| Memory vs full-history answers | **94%**   | 90%          | **91% fewer** reader prompt tokens | 100 paired LongMemEval-S questions |

Both coding setups use Claude Code (`claude-sonnet-5`) on the ClickHouse codebase; cost is the whole session's model bill, excluding Loom's server-side model calls, hosting and indexing. Answer quality measures coverage of a verified answer's key points, with a contradiction penalty. File localization counts whether the right file is among the up to three files the agent is asked to name. On 24 multi-hop questions the saving was 6%.

The memory row uses the same `gpt-5` reader. Token savings exclude memory construction; the 94% vs 90% gap is descriptive, not statistically established.

SWE-bench measures file localization, not issue resolution. Issues with a changed file in the first 10: **82%** for code search, **57%** for BM25, and **76.5%** in the first 5. [Results ledger](./docs/benchmarks/results.md)

## Connect your agent

On the machine running Loom, the plugins need no token. Skip this if the installer already connected your agent.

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

## Models and keys

The stock setup boots with no API key. Semantic search uses a small local embedding model and needs no network. Choose a provider under **Settings → Models & keys** when you want extraction and written answers. [Models and API keys](./docs/getting-started/models-and-keys.md)

[Documentation](https://loom.clickhouse.com/docs) · [FAQ](./docs/faq.md) · [Contributing](./CONTRIBUTING.md) · [Security](./SECURITY.md) · [`llms.txt`](https://loom.clickhouse.com/docs/llms.txt)

Apache-2.0 · [License](./LICENSE) · [Notice](./NOTICE)
