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

Coding agents start each session knowing nothing about your codebase. The notes you leave them, in a rules file or a memory tool, go out of date the moment someone refactors the code, and nothing tells the agent. ClickHouse Loom keeps what your agents learn linked to the function or file it is about, shares it across Claude Code, Codex and Cursor, and flags a lesson when its code changes.

It is open source (Apache-2.0) and runs on your machine or your team's server, so your code and your memory stay with you.

**Just you, on one machine.** Loom Lite, from PyPI. No Docker, no database to run:

```bash
uvx --python 3.13 clickhouse-loom-lite
```

**Your team.** The full server in Docker, with accounts and shared namespaces ([multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode)):

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

Then [connect your agent](#connect-your-agent). Both answer on http://localhost:7777, the plugins need no token on that machine, and the stock setup runs without any API key.

## What happens when the code changes

An agent fixes a rounding bug in `billing/invoice.py` and saves the lesson. Loom links it to the function it is about.

Later, a teammate rewrites that function and commits. Once the commit is indexed, the next Claude Code or Codex session that edits the file is shown the lesson with a warning, before it edits:

```text
Loom: 1 memory anchored to billing/invoice.py — read before editing:
code_state and rev describe the repository as indexed, not your checkout.
- invoice-rounding (code_state=changed rev=3d6f0b4c2a1e first_written=<day>) (its code changed since it was written, commit 7ee9ceb71e86: check before relying on it): Round each line item to cents before summing; summing first drifts the total by a cent.
```

The same line in a rules file would read exactly as it did the day it was written.

If the function was only renamed or moved, the lesson follows it, and a read whose text still uses the old name says where the code is now:
``(code moved: `reader::fetch_rows` is now `reader::load_rows` at src/reader.py:12-40)``. Whitespace, comments and most formatter changes do not flag anything.
[Memory linked to code](./docs/use-cases/memory-linked-to-code.md)

<p align="center">
  <img src="./docs/assets/screenshots/memory-linked-code.webp" width="88%" alt="A memory's detail in the dashboard: its linked code, one definition current and one changed since a commit">
</p>

## Stop re-explaining your codebase every session

- **Each session starts where the last one stopped.** The Claude Code and Codex plugins load a short primer at session start and write a session brief at each compaction and at session end, so the next session, or the next tool, picks up the thread. [Claude Code plugin](./docs/features/integrations/claude-code.md) · [Trace and resume](./docs/guides/trace-and-resume.md)
- **Less grepping.** Loom indexes your repositories: definitions, callers and what a change touches, in Python, TypeScript, Go, C and C++, Java, Rust, C#, Kotlin, Swift, PHP, Ruby and more. When an agent greps or reads a whole file in an indexed repository, the plugins can answer from the index instead. [Code index](./docs/use-cases/code-intelligence.md) · [Languages](./docs/features/code-index/overview.md#language-support)
- **Bring the notes you already have.** If Claude Code auto memory or Codex memories already hold notes, the plugin tells you, and you can import them into Loom or keep both. [Use Loom with native memory](./docs/guides/use-loom-with-native-memory.md)

## Fix a mistake once, not every week

- **The lesson shows up where the mistake happens.** Before an agent edits a file, the Claude Code and Codex plugins show that file's lessons. Loom's code tools return them too, for any agent, so a fix learned in one session reaches the next one at the right moment. [Memory linked to code](./docs/use-cases/memory-linked-to-code.md#what-you-get)
- **Old lessons do not mislead.** A lesson whose code changed usually ranks below the next three results, and one whose code is gone is left out of search by default. You choose whether Loom only flags, retires, or checks the claim against the new code. [Policies](./docs/use-cases/memory-linked-to-code.md#what-you-get)
- **A wrong lesson can be removed.** Reject it, and the history of every fact says who wrote it and when it changed. [Memory](./docs/concepts/memory.md)

## Keep your rules file short and true

A rules file is still the best place for rules everyone must follow: every agent and every person reads it, with or without Loom. Loom helps keep it that way. It turns the rules a person stated in coding sessions into proposed lines for `AGENTS.md` or `CLAUDE.md`, as an edit a person reviews like any other change, and a GitHub Actions workflow can open it as a pull request. Once the default branch holds a rule, Loom stops serving the same memory to that client, so nothing is said twice.
[Repository instruction files](./docs/features/memory/repo-instructions.md)

## One memory for every agent and every teammate

- **Every tool reads the same memory.** Claude Code and Codex through their plugins, Cursor through its plugin or MCP, plus Gemini CLI, VS Code, any MCP client, and the Python and TypeScript SDKs. Cursor has no hooks, so it reads lessons through the tools rather than at session start. [Connect a coding agent](./docs/getting-started/connect-a-coding-agent.md)
- **Shared, with limits.** Namespaces, roles and tokens decide who reads and writes what. [Namespaces and sharing](./docs/features/namespaces-and-sharing.md)
- **Parallel agents see each other.** Before an edit, the plugins tell an agent when another active run is changing the same file or a symbol it calls. Agents can ask a person a question, and the answer is kept as a decision so the same question is not asked again. [Parallel coding agents](./docs/use-cases/parallel-coding-agents.md)
- **Decisions stay decided.** Decision records and cited documents live beside the code, and runs link to the commits and pull requests they produced. [Decisions](./docs/use-cases/decisions.md) · [Document search](./docs/use-cases/document-search.md) · [Runs and PR history](./docs/use-cases/runs-and-pr-history.md)

## You decide what gets saved

- **Off the record.** Type `loom: off-record` as the first line of a prompt and the rest of the session sends nothing to Loom. `loom: no-recall` answers one prompt with no recall and no file context. [Off the record](./docs/features/integrations/claude-code.md#off-the-record)
- **Review before it is used.** Turn on capture review and the memories Loom learns from your sessions wait until you keep them. What your agent saves on purpose is not held. [Capture review](./docs/features/integrations/claude-code.md#capture-review)
- **Your data, readable and portable.** It stays on your server. Export a namespace as plain Markdown, and import it into another Loom namespace. [Export as Markdown](./docs/features/integrations/okf.md)

## How it compares

|                                                  | Rules file in the repo | Memory layer for chat facts | Session memory plugin for one developer | Code search or code graph server | ClickHouse Loom                  |
| ------------------------------------------------ | ---------------------- | --------------------------- | --------------------------------------- | -------------------------------- | -------------------------------- |
| Carries lessons into the next session            | Yes                    | Yes                         | Yes                                     | No                               | Yes                              |
| Tells the agent when a lesson's code changed     | No                     | Not in their docs           | Not in their docs                       | No lessons to flag               | Yes, after the commit is indexed |
| Indexes your code (definitions, callers, impact) | No                     | Not in their docs           | Not in their docs                       | Yes                              | Yes                              |
| Shared across tools and teammates                | Yes, through git       | Varies                      | Mostly one person                       | Code only                        | Yes, with namespaces and roles   |
| Read by every agent with nothing installed       | Yes                    | No                          | No                                      | No                               | No                               |
| Setup                                            | None                   | Library, server or hosted   | A plugin                                | A server                         | One command                      |

Each tool, named, with links to its own docs: [memory tools for coding agents compared](./docs/guides/compare-coding-agent-memory.md).

## When Loom is not the right pick

- One person, one repository, and a short rules file that already works. Keep the rules file.
- You want an in-process library for one agent's short-lived memory, an agent framework, or a hosted service you do not run. Loom is a server you run.
- Offering a tool does not make the model call it, and your orchestration still runs the agents, tests and approvals.
- Uncommitted edits do not flag a lesson; the check runs after a commit is indexed.
- Loom Lite is for one person and one process. A team runs the Docker server.

[When Loom does not fit](./docs/getting-started/overview.md#when-it-does-not-fit)

## Measured results

| Evaluation                     | With Loom | Without Loom | Efficiency gain                    | Scope                              |
| ------------------------------ | --------- | ------------ | ---------------------------------- | ---------------------------------- |
| Coding-agent answer quality    | **0.84**  | 0.78         | **20% lower** model cost           | 24 questions × 3 paired runs       |
| Coding-agent file localization | **96.4%** | 91.4%        | **21% lower** model cost           | 36 questions × 10 paired runs      |
| Memory vs full-history answers | **94%**   | 90%          | **91% fewer** reader prompt tokens | 100 paired LongMemEval-S questions |

Both coding setups use Claude Code (`claude-sonnet-5`) on the ClickHouse codebase;
cost is the whole session's model bill, excluding Loom's server-side model calls, hosting
and indexing. Answer quality measures coverage of a verified answer's key points, with a
contradiction penalty. File localization counts whether the right file is among the up to
three files the agent is asked to name at the end of its answer. On a third set, 24
multi-hop questions, the saving was 6%.
[Coding-agent cost](./docs/use-cases/coding-agent-cost.md)

The memory row compares retrieved memories with full conversation history using the same
`gpt-5` reader. Token savings exclude memory construction; the 94% vs 90% accuracy
difference is descriptive, not statistically established.

| Evaluation                                         | Result                                                                                             |
| -------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| LongMemEval-S fixed `gpt-5` reader (500 questions) | **92.0%** answer accuracy from the top 200 memories.                                               |
| LongMemEval-S, Loom's `memory.ask` (500 questions) | **96.6%** answer accuracy, with its own configured answer models.                                  |
| LoCoMo (all 10 conversations)                      | **89.6%** answer accuracy; **90.8%** correct abstentions on adversarial questions.                 |
| Conceptual code search (36 questions)              | Gold-file recall **91.2%** at 5 / **97.2%** at 10; MRR **0.91**.                                   |
| SWE-bench Verified file localization (200 issues)  | Issues with a changed file in the first 10: **82%** vs **57%** for BM25; **76.5%** in the first 5. |

These measure different tasks, not one aggregate score. SWE-bench measures file localization, not issue resolution.
Results are specific to the tested workloads. The [results ledger](./docs/benchmarks/results.md) has the protocols, models, artifacts and the
weaker and negative findings.
[Methodology](./docs/benchmarks/methodology.md) ·
[coverage and known gaps](./docs/benchmarks/coverage.md) ·
[evaluate on your workload](./docs/getting-started/evaluate.md)

## Connect your agent

If the installer already connected your agent, skip this. On the machine running Loom, the plugins need no token:

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Start a new session. In Codex, run `codex` once and approve the plugin's hooks. Tell the agent something worth keeping, then ask about it in the next session.

Cursor lists Loom as a [plugin](https://cursor.com/marketplace/clickhouse/clickhouse-loom) and an [MCP server](https://cursor.com/marketplace/mcp/loom). On the machine running Loom, this button adds the [local MCP entry](./docs/features/integrations/cursor.md#mcp-tools):

[![Add Loom to Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

In VS Code, these buttons add a local entry to the editor profile ([VS Code](./docs/features/integrations/vscode.md)):

[![Add Loom to VS Code](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![Add Loom to VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

For a team server, pass
`--config "server_url=https://<loom>/mcp?toolset=coding&schema_profile=plugin" --config token=…`
to Claude Code, or point Codex at it as described in [connect a coding
agent](./docs/getting-started/connect-a-coding-agent.md). Create tokens in **Settings →
Tokens**. Gemini CLI, other MCP clients and [the SDK](./docs/getting-started/first-agent.md) are covered there too.

## Models and keys

The stock setup boots with no API key. Semantic search uses a small local embedding model and needs no network. To extract memories from conversations and get written answers, choose a provider and model under **Settings → Models & keys**. Your agent's own login does not supply Loom's keys.
[Models and API keys](./docs/getting-started/models-and-keys.md) ·
[Loom Lite](./docs/use-cases/loom-lite.md) ·
[Quickstart](./docs/getting-started/quickstart.md) ·
[Team deployment](./docs/operations/deployment.md)

## Documentation and contributing

[Documentation](https://loom.clickhouse.com/docs) · [FAQ](./docs/faq.md) ·
[Contributing](./CONTRIBUTING.md) · [Security reporting](./SECURITY.md) ·
[`llms.txt`](https://loom.clickhouse.com/docs/llms.txt)

Apache-2.0 · [License](./LICENSE) · [Notice](./NOTICE)
