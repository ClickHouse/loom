<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="GitHub stars" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="Python SDK on PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://pypi.org/project/clickhouse-loom-lite/"><img alt="Loom Lite on PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom-lite?label=loom%20lite"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="TypeScript SDK on npm" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="./LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
</p>

ClickHouse Loom is memory for coding agents, linked to your code. A code index and documents support that memory, on one server you run.

<p align="center">
  Agents stay right. Sessions cost less.<br>
  ClickHouse Loom saves what your agent learns next to the function it is about, and warns the agent when that function has changed.
</p>

<p align="center">
  In paired Claude Code runs on the ClickHouse codebase, sessions with Loom scored higher and cost about 20% less.
  <a href="#measured-results">Measured results</a>
</p>

The problem. Rules in `CLAUDE.md` and architecture notes go stale as the code changes, and nobody notices until the agent acts on one. Agents re-learn the same codebase every session and burn context doing it.

<p align="center">
  <img src="./docs/assets/readme/before-edit.gif" width="100%" alt="Before an edit of billing.py, Loom prints the lesson and marks it changed since a commit">
</p>

One person runs Loom Lite on localhost, with no Docker and no login. A team runs the same server with accounts.

## Try it <a id="get-started"></a>

On a laptop, no Docker. Python 3.12 or 3.13. One person and one process: memory, a code index and documents. The code index's compiler tiers are off. [Loom Lite](./docs/use-cases/loom-lite.md)

```bash
uvx --python 3.13 clickhouse-loom-lite
# or install once, then:
pipx install --python 3.13 clickhouse-loom-lite
clickhouse-loom-lite
```

With Docker, for a team:

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

The dashboard is [http://localhost:7777/](http://localhost:7777/). Run the Docker command again to upgrade that install in place. On that machine, connect an agent. The plugins need no token, and they use that URL for Lite or Docker.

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

A team starts in [multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode) and keeps the server on TLS. [Deployment](./docs/operations/deployment.md#identity-modes)

The image boots with a small local embedding model and a stand-in model that writes no summaries. Point both at a provider under **Settings → Models & keys**. [Models and keys](./docs/getting-started/models-and-keys.md)

## Use cases <a id="what-loom-is-for"></a>

- **The agent forgets between sessions.** Solo or a team. A lesson saved in one session is there in the next. Claude Code and Codex load it when a session starts. [Connect an agent](./docs/getting-started/connect-a-coding-agent.md#how-do-i-give-claude-code-shared-memory)
- **The notes in `CLAUDE.md` and `AGENTS.md` go stale.** The file stays as written when the function changes. Loom flags the lesson and names the commit, and can propose lines for a person to review. [Instruction files](./docs/features/memory/repo-instructions.md)
- **Every session re-explains the codebase.** Solo or a team. Search finds the function, the file and the callers from the indexed commit. [Index a repository](./docs/getting-started/quickstart.md#optional-index-a-repository-on-the-released-stack)
- **Several agents do not share what they learned.** Solo: localhost, no login, and the agents on that machine share it. Team: accounts and a token per person. [Multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode)
- **The agent greps the whole repository.** Search the index instead of reading every file. The numbers are in [Measured results](#measured-results). [Code index](./docs/use-cases/code-intelligence.md)
- **The answer is in an internal document.** Search returns the passage and the document it came from. [Document search](./docs/use-cases/document-search.md)

## Limits

- Cursor reads the same lessons and does not load them when a session starts.
- An edit that is not committed does not flag a lesson, and nothing is read from an uncommitted checkout.
- A document kept beside a repository is not the link that flags a lesson.
- Loom does not rewrite `CLAUDE.md` or `AGENTS.md`. A person reviews proposed lines. Claude Code and Codex can apply them, and a [GitHub Actions workflow](./docs/features/memory/repo-instructions.md#from-github-actions) opens a pull request.
- A loop that corrects a wrong lesson is still rolling out. [Roadmap](https://github.com/ClickHouse/loom/issues/1232)
- Loom is not an agent framework, and offering a tool does not make the model call it. [When it does not fit](./docs/getting-started/overview.md#when-it-does-not-fit)

## Why Loom

|                           | A markdown file           | Grep                             | Loom                                  |
| ------------------------- | ------------------------- | -------------------------------- | ------------------------------------- |
| When the function changes | The file stays as written | Finds the file. Stores no lesson | Flags the lesson and names the commit |
| Several agents            | Whoever has the file      | Whoever has the checkout         | One server you run                    |

Named tools, each fact from that tool's own docs: [compare memory tools for coding agents](./docs/guides/compare-coding-agent-memory.md).

## How it works <a id="what-happens-when-code-moves"></a>

1. **Index the repository.** Definitions, callers and the commit they came from.
2. **Save a lesson on the function.** After that commit is indexed, the lesson follows a move and is flagged when the function changes. Whitespace and comments do not flag it. [How linking works](./docs/concepts/memory.md#memories-linked-to-code)
3. **Search documents beside the code.** A hit names the document it came from.

<p align="center">
  <img src="./docs/assets/readme/dashboard.gif" width="100%" alt="Dashboard: a saved lesson flagged because its function changed, a search for that function, then a cited document">
</p>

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

## Measured results <a id="benchmark-details"></a>

| Evaluation                     | With Loom | Without Loom | Efficiency gain                    | Scope                              |
| ------------------------------ | --------- | ------------ | ---------------------------------- | ---------------------------------- |
| Coding-agent answer quality    | **0.84**  | 0.78         | **20% lower** model cost           | 24 questions × 3 paired runs       |
| Coding-agent file localization | **96.4%** | 91.4%        | **21% lower** model cost           | 36 questions × 10 paired runs      |
| Memory vs full-history answers | **94%**   | 90%          | **91% fewer** reader prompt tokens | 100 paired LongMemEval-S questions |

Both coding setups use Claude Code (`claude-sonnet-5`) on the ClickHouse codebase; cost is the whole session's model bill, excluding Loom's server-side model calls, hosting and indexing. Answer quality measures coverage of a verified answer's key points, with a contradiction penalty. File localization counts whether the right file is among the up to three files the agent is asked to name.

The memory row compares retrieved memories with full conversation history using the same `gpt-5` reader. Token savings exclude memory construction; the 94% vs 90% accuracy difference is descriptive, not statistically established.

**Separately, Loom's `memory.ask` configuration scored 96.6% answer accuracy on all 500 LongMemEval-S questions.** This is a product evaluation with its own configured answer models, not the fixed-reader comparison above.

On SWE-bench Verified, 200 issues, this is file localization, not issue resolution. Issues with a changed file in the first 10: code search **82%**, BM25 over every indexed file **57%**, and **76.5%** in the first 5. BM25 over `.py` files only is 79%, and that paired gap is not distinguishable. [SWE-bench Verified file localization](./docs/benchmarks/results.md#swe-bench-verified-file-localization)

[Protocols and artifacts](./docs/benchmarks/results.md)

## Integrations

[Claude Code](./docs/features/integrations/claude-code.md) · [Codex](./docs/features/integrations/codex.md) · [Cursor](./docs/features/integrations/cursor.md) · [Gemini CLI](./docs/features/integrations/gemini-cli.md) · [VS Code](./docs/features/integrations/vscode.md) · [other MCP clients](./docs/features/integrations/mcp-clients.md) · [Python](./docs/reference/python-sdk.md) · [TypeScript](./docs/reference/typescript-sdk.md) · [Rust](./docs/reference/rust-sdk.md) · [Go](./sdk/go/README.md) · [.NET](./sdk/dotnet/README.md)

## FAQ

- **Why not just a `CLAUDE.md` or a rules file?** The file stays as written when the function changes. Loom flags the lesson and names the commit. A person reviews any lines Loom proposes.
- **Why self-host?** The server runs on a machine you choose. A laptop runs Loom Lite. A team runs the Docker install, with accounts, and keeps it on TLS.
- **What happens when the code moves?** Once the repository is indexed, a lesson follows the function when it moves, and is flagged when the function changes. Whitespace and comments do not flag it.
- **Does it work for a solo developer on a laptop?** Yes. `clickhouse-loom-lite` is one process on localhost, with no Docker: memory, a code index and documents for the agents on that machine. The compiler tiers of the code index are off.

[Documentation](https://loom.clickhouse.com/docs) · [contributing](./CONTRIBUTING.md) · [issues](https://github.com/ClickHouse/loom/issues) · [security](./SECURITY.md) · [Apache-2.0](./LICENSE)

If Loom is useful on your machine, a [star](https://github.com/ClickHouse/loom/stargazers) helps other people find it.

<p align="center">
  <!-- languages -->
  English · <a href="./i18n/zh-CN/README.md">简体中文</a> · <a href="./i18n/ja/README.md">日本語</a> · <a href="./i18n/ko/README.md">한국어</a> · <a href="./i18n/pt-BR/README.md">Português (Brasil)</a> · <a href="./i18n/es/README.md">Español</a>
  <!-- /languages -->
</p>

The captures are [`before-edit.tape`](./docs/assets/readme/tapes/before-edit.tape) and [`record-dashboard.mjs`](./docs/assets/readme/scripts/record-dashboard.mjs), recorded against a server built from this repository.
