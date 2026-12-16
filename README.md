<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="GitHub stars" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="Python SDK on PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://pypi.org/project/clickhouse-loom-lite/"><img alt="Loom Lite on PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom-lite?label=loom%20lite"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="TypeScript SDK on npm" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="./LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
</p>

A coding agent's notes go stale when the code changes, and the next session does not know. ClickHouse Loom saves a lesson next to the function it is about and flags that lesson when the function changes.

**One person, on a laptop.** [Loom Lite](./docs/use-cases/loom-lite.md) is `clickhouse-loom-lite` on PyPI. No Docker. Python 3.12 or 3.13, and at least 4 GiB of memory:

```bash
uvx --python 3.13 clickhouse-loom-lite
```

Or install it once with `pipx install --python 3.13 clickhouse-loom-lite`, then run `clickhouse-loom-lite`. On Lite, the fast code tier runs and the compiler tiers stay off.

**A team.** The same server, with accounts:

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

The dashboard is [http://localhost:7777/](http://localhost:7777/). Run the Docker command again to upgrade that install in place. Connect an agent on that machine. The plugins need no token, and they use that URL for Lite or Docker.

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Cursor: the [plugin](https://cursor.com/marketplace/clickhouse/clickhouse-loom) and [MCP](https://cursor.com/marketplace/mcp/loom). [Add Loom to VS Code](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D) · [Add Loom to VS Code Insiders](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

A team starts in [multi-user mode](./docs/getting-started/quickstart.md) and keeps the server on TLS. [Deployment](./docs/operations/deployment.md)

The image boots with a small local embedding model and a stand-in model that writes no summaries. Point both at a provider under **Settings → Models & keys**. [Models and keys](./docs/getting-started/models-and-keys.md)

<p align="center">
  <img src="./docs/assets/readme/before-edit.gif" width="100%" alt="Before an edit of billing.py, Loom prints the lesson and marks it changed since a commit">
</p>

## When the code changes

1. Index the repository. Search then finds the function, the file and the callers from that commit.
2. Save a lesson on the function. After that commit is indexed, the lesson follows a move and is flagged when the function changes. Whitespace and comments do not flag it. [How linking works](./docs/concepts/memory.md)
3. Search documents beside the code. A hit names the document it came from.

## Measured results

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

## Limits

- Cursor reads the same lessons and does not load them when a session starts.
- An edit that is not committed does not flag a lesson, and nothing is read from an uncommitted checkout.
- A document kept beside a repository is not the link that flags a lesson.
- Loom does not rewrite `CLAUDE.md` or `AGENTS.md`. A person reviews proposed lines. Claude Code and Codex can apply them, and a [GitHub Actions workflow](./docs/features/memory/repo-instructions.md) opens a pull request.
- Loom is not an agent framework, and offering a tool does not make the model call it. [When it does not fit](./docs/getting-started/overview.md)

## FAQ

- **Why not just a `CLAUDE.md` or a rules file?** The file stays as written when the function changes. Loom flags the lesson and names the commit. A person reviews any lines Loom proposes.
- **Why self-host?** The server runs on a machine you choose. A laptop runs Loom Lite. A team runs the Docker install, with accounts, and keeps it on TLS.
- **What happens when the code moves?** Once the repository is indexed, a lesson follows the function when it moves, and is flagged when the function changes. Whitespace and comments do not flag it.

[Claude Code](./docs/features/integrations/claude-code.md) · [Codex](./docs/features/integrations/codex.md) · [Cursor](./docs/features/integrations/cursor.md) · [Gemini CLI](./docs/features/integrations/gemini-cli.md) · [VS Code](./docs/features/integrations/vscode.md) · [other MCP clients](./docs/features/integrations/mcp-clients.md) · [Python](./docs/reference/python-sdk.md) · [TypeScript](./docs/reference/typescript-sdk.md) · [Rust](./docs/reference/rust-sdk.md) · [Go](./sdk/go/README.md) · [.NET](./sdk/dotnet/README.md)

[Documentation](https://loom.clickhouse.com/docs) · [contributing](./CONTRIBUTING.md) · [issues](https://github.com/ClickHouse/loom/issues) · [security](./SECURITY.md) · [Apache-2.0](./LICENSE)

If Loom is useful on your machine, a [star](https://github.com/ClickHouse/loom/stargazers) helps other people find it.

<p align="center">
  <!-- languages -->
  English · <a href="./i18n/zh-CN/README.md">简体中文</a> · <a href="./i18n/ja/README.md">日本語</a> · <a href="./i18n/ko/README.md">한국어</a> · <a href="./i18n/pt-BR/README.md">Português (Brasil)</a> · <a href="./i18n/es/README.md">Español</a>
  <!-- /languages -->
</p>

The capture is [`before-edit.tape`](./docs/assets/readme/tapes/before-edit.tape), recorded against a server built from this repository.
