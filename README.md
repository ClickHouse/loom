<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="GitHub stars" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="Python SDK on PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="TypeScript SDK on npm" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="./LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <a href="https://glama.ai/mcp/servers/ClickHouse/loom"><img alt="MCP server score" src="https://glama.ai/mcp/servers/ClickHouse/loom/badges/score.svg"></a>
  <a href="https://github.com/ClickHouse/loom/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush"><img alt="CI on main" src="https://github.com/ClickHouse/loom/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push"></a>
  <a href="https://scorecard.dev/viewer/?uri=github.com/ClickHouse/loom"><img alt="OpenSSF Scorecard" src="https://api.scorecard.dev/projects/github.com/ClickHouse/loom/badge"></a>
</p>

<p align="center">
  <!-- languages -->
  English · <a href="./i18n/zh-CN/README.md">简体中文</a> · <a href="./i18n/ja/README.md">日本語</a> · <a href="./i18n/ko/README.md">한국어</a> · <a href="./i18n/pt-BR/README.md">Português (Brasil)</a> · <a href="./i18n/es/README.md">Español</a>
  <!-- /languages -->
</p>

<p align="center">
  Coding agents forget. The notes you leave them go stale.<br>
  ClickHouse Loom keeps a lesson linked to the function it describes, and flags that lesson when the code changes.
</p>

<p align="center">
  <img src="./docs/assets/readme/lesson-flagged.gif" width="88%" alt="code.symbol on fetch_page: the linked lesson reads code_state=changed and names the commit that edited the function">
</p>

Memory, a code index and docs, on one server you run. The default install is localhost, with no login. A team runs the same server with accounts and tokens.

<p align="center">
  <a href="#use-cases">Use cases</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#try-it">Try it</a> ·
  <a href="#what-loom-is-for">What Loom is for</a> ·
  <a href="#measured-results">Benchmarks</a> ·
  <a href="#get-started">Get started</a> ·
  <a href="https://loom.clickhouse.com/docs">Documentation</a>
</p>

| Question                                       | Answer                                                                                                                                                                                                                                                                                                    |
| ---------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Why not a `CLAUDE.md` or `AGENTS.md`?          | The file stays as written when the function changes. A lesson that names one definition is flagged `changed` and names the commit. `memory.instructions_plan` can propose lines for the file; the op writes nothing, and a person reviews them.                                                           |
| What happens when stored knowledge goes stale? | After the commit is indexed, the link reads `changed`, `moved`, `unresolved` or `missing`. Whitespace, comments and most formatter edits stay `fresh`. Search usually ranks a stale link below the next three results. A pinned, locked or verified lesson stays.                                         |
| Does my code leave my machine?                 | You run the server. The personal install binds localhost and does not ask you to log in. A team runs that server on its own machines, with auth on.                                                                                                                                                       |
| Where is the proof?                            | File localization, not issue resolution. On 200 SWE-bench Verified issues, `code.search` hit@10 is 82% against 57% for BM25 over every indexed file. BM25 over `.py` files only is 79%, and that gap is not distinguishable. [Results](./docs/benchmarks/results.md#swe-bench-verified-file-localization) |
| How do I try it?                               | Docker, then [one command](#try-it). The dashboard is `http://localhost:7777/`.                                                                                                                                                                                                                           |

## Use cases

Each one is a problem developers describe, the feature on main that answers it, and the way to start. A package that runs without Docker is not on PyPI yet; until it is, the start is the server below. [Loom Lite](./docs/use-cases/loom-lite.md)

### The agent forgets between sessions

The next session starts from scratch. Nothing the agent learned last time is there unless it was written down.

**Loom.** `memory.set` stores the lesson. `memory.search` reads it back in a later session. The Claude Code and Codex plugins load context at session start and capture the session as it runs. The Cursor plugin installs MCP tools and skills and has no hooks, so it does not load that block by itself; it, and any other MCP client, reads the same lessons from Loom's tools.

**Start.** [Try it](#try-it), then [connect Claude Code](./docs/getting-started/connect-a-coding-agent.md#how-do-i-give-claude-code-shared-memory). On the machine running a personal install, the plugins need no token, and several agents on that machine share the `dev/local` namespace. A team uses [one namespace and a token per person](./docs/getting-started/connect-a-coding-agent.md#share-a-team-namespace-with-separate-credentials).

### `CLAUDE.md` and `AGENTS.md` go stale

The instruction file drifts. It still describes the function as it was.

**Loom.** A lesson that names one definition is linked to it. When that definition changes, the link reads `changed` and names the commit; a rename that still matches reads `moved`. Loom does not rewrite the instruction file on its own. `memory.instructions_plan` turns rules a person stated into proposed lines. The op writes nothing. The Claude Code and Codex plugins can apply the edit after review. A team can run the [GitHub Actions workflow](./docs/features/memory/repo-instructions.md#from-github-actions), which opens a pull request and leaves the file unchanged until someone merges it.

**Start.** [Memory linked to code](./docs/use-cases/memory-linked-to-code.md) · [instruction files](./docs/features/memory/repo-instructions.md)

<p align="center">
  <img src="./docs/assets/readme/lesson-linked.gif" width="88%" alt="memory.for_file prints the lesson anchored to billing.py before an edit, and the link reads fresh">
</p>

### Re-explaining the codebase every session

Every session spends its first stretch finding the function, the caller and the file the task is about.

**Loom.** An indexed repository answers `code.search`, `code.symbol`, `code.callers` and `code.impact` from the commit that was indexed. Lessons saved on those symbols come back with them. Nothing is read from an uncommitted checkout. Uncommitted editor changes do not flag a link; the check runs after the commit is indexed.

**Start, one person or a team.** [Index a repository](./docs/getting-started/quickstart.md#optional-index-a-repository-on-the-released-stack). On the released image, adding a repository from the dashboard is refused until the sandbox can run; the quickstart lists the repository in `LOOM_CODE_REPOS_JSON` instead.

### Several agents do not share what they learned

Two agents, or two people, each keep a private scratchpad. The next person redoes the investigation.

**Loom.** One server. A personal install has no login: every agent on that machine uses namespace `dev/local`. A team install has accounts, namespaces and tokens scoped to a role. A fact saved in one session is readable in another session that holds the same namespace.

**Start.** Personal: [Try it](#try-it). Team, from the first boot: [multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode), then [share the namespace](./docs/getting-started/connect-a-coding-agent.md#share-a-team-namespace-with-separate-credentials). The same features run in both; single-user is not a smaller edition. [Helm](./docs/operations/kubernetes.md) is the Kubernetes install.

### The agent greps the whole repository

The agent walks the tree because it cannot name the file.

**Loom.** `code.search` ranks indexed files from the query. On a stratified 200-issue sample of SWE-bench Verified (seed 7), hit@10 is 82% for `code.search` and 57% for BM25 over every indexed file. BM25 over `.py` files only is 79%; paired, that gap is not distinguishable. This is file localization, not issue resolution: Loom does not generate a patch or run the repository's tests. [Ledger](./docs/benchmarks/results.md#swe-bench-verified-file-localization)

**Start.** The same index as above. [Code index](./docs/use-cases/code-intelligence.md)

### Internal docs the agent cannot find

The runbook is in the repo, or in a PDF, and the agent never quotes it.

**Loom.** `knowledge.search` returns the passage, `source_uri` and the revision. PDF, `.docx` and `.pptx` go through the extractor that ships in the install. A document kept on a repository's code namespace is grouped with that repository. That grouping is not the symbol link that flags a lesson when a function changes.

**Start.** `loom demo` uploads this repository's `AGENTS.md` and, with the stock fake LLM, prints the top `knowledge.search` hits. [Ask a document](./docs/getting-started/quickstart.md#optional-ask-a-question-about-a-document) · [Document search](./docs/use-cases/document-search.md)

<p align="center">
  <img src="./docs/assets/readme/search.gif" width="88%" alt="code.search returns billing.py, code.callers names the caller, and knowledge.search cites runbooks/refunds.md at a revision">
</p>

## How it works

1. **Index the repository.** Definitions, callers and change impact. [Code index](./docs/use-cases/code-intelligence.md)
2. **Save a lesson on the symbol.** The Claude Code and Codex plugins print a file's lessons before an edit, as in the capture above. Any MCP client reads them from the code tools. [Memory linked to code](./docs/use-cases/memory-linked-to-code.md)
3. **Search docs beside the code.** A hit cites the document and the revision. [Document search](./docs/use-cases/document-search.md)

Corrections, where an agent reports a wrong lesson and a person accepts the fix, are still rolling out. [Roadmap](https://github.com/ClickHouse/loom/issues/1232) · [Curator](./docs/architecture/curator.md) · [Knowledge factory](./docs/use-cases/knowledge-factory.md)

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

Agents reach Loom over MCP, HTTP, or the Python, TypeScript, Rust, Go and .NET SDKs. Memory and the code index are stored in [ClickHouse](./docs/use-cases/self-hosted-clickhouse.md). A deployment can choose [Postgres at first boot](./docs/operations/postgres.md) for live memory and knowledge state. The server is [Apache-2.0](./LICENSE). [Self-host with Docker or Helm](./docs/operations/kubernetes.md).

## What happens when code moves

A lesson is linked only when a name matches one definition. On a later indexed commit the link follows that definition when one successor is clearly it: the same name after a file move, or a rename whose text is the same or close. A token change reads `changed` and names the commit. If the definition cannot be placed, the link reads `unresolved` when the worker is unsure and `missing` when it is not found. The lesson text is rewritten only in the repository's code namespace, and only when the swap is certain and the lesson is not pinned, locked, verified or attested.

`retire_removed` (the default) leaves a lesson whose code is all gone out of search. `flag` only flags. `revise` re-anchors a claim that still holds. A fact that names no indexed definition is not rechecked. A default read drops a row past `valid_to`, and past `expires_at` when a writer or the namespace set an expiry. The install command runs the released image. `known_as_of` and `memory.amend` are on main and are not in that image.

[Linking](./docs/concepts/memory.md#memories-linked-to-code) · [policies](./docs/use-cases/memory-linked-to-code.md#what-you-get) · [validity](./docs/features/memory/writing.md#validity-time-valid_at-and-valid_to)

## Try it

To try it with nothing installed, open it in a codespace:

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/ClickHouse/loom?quickstart=1)
([what it runs and who can reach it](./docs/getting-started/quickstart.md#try-it-in-github-codespaces))

For the default personal installation, with Docker installed (on Windows, in a WSL 2 terminal where `docker` works: Docker Desktop with its WSL integration on, or Docker Engine installed in the distribution):

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

Run it from your home directory, or another [directory only you can write to](./docs/getting-started/quickstart.md#fast-path-released-image-no-clone). The installer starts Loom and ClickHouse, applies migrations and prints the dashboard URL: **http://localhost:7777/**. On a new install it checks that a memory saves and reads back. [Quickstart and pinned releases](./docs/getting-started/quickstart.md)

A restart of that server, played back at 2.5×, until health answers. The install itself is the command above; this capture is only the restart.

<p align="center">
  <img src="./docs/assets/readme/spin-up.gif" width="88%" alt="A quickstart server restart, played at 2.5 times, until health reports status ok with the local embedder">
</p>

Then save a memory. A fresh personal install needs no token. These are the quickstart calls:

```bash
curl -sX POST http://localhost:7777/v1/memory.set -H 'Content-Type: application/json' \
  -d '{"memory_key":"deploy_window","value":"Tue and Thu only; never Friday."}'

curl -sX POST http://localhost:7777/v1/memory.get -H 'Content-Type: application/json' \
  -d '{"memory_key":"deploy_window"}' | jq '{found, value}'

curl -sX POST http://localhost:7777/v1/memory.search -H 'Content-Type: application/json' \
  -d '{"query":"when can we deploy?"}' | jq '.results[0].content_excerpt'
```

<p align="center">
  <img src="./docs/assets/readme/quickstart.gif" width="88%" alt="Health ok on the stock server, then memory.set, memory.get and memory.search for the deploy window">
</p>

The stock image embeds with a small local model and answers with the fake LLM, which writes no summaries. [Models and keys](./docs/getting-started/models-and-keys.md) is how you point both at a provider. The agent's own CLI login does not supply those keys.

## What Loom is for

- **Memory linked to code.** [Memory linked to code](./docs/use-cases/memory-linked-to-code.md)
- **The code index.** [Code index](./docs/use-cases/code-intelligence.md) · [languages](./docs/features/code-index/overview.md#language-support)
- **Document search with citations.** [Document search](./docs/use-cases/document-search.md)
- **One server for several coding agents.** [Connect a coding agent](./docs/getting-started/connect-a-coding-agent.md) · [compare setups](./docs/guides/compare-coding-agent-memory.md)
- **A multi-user server.** Namespaces, roles and tokens. [Multi-user mode](./docs/getting-started/quickstart.md#start-in-multi-user-mode) · [namespaces](./docs/features/namespaces-and-sharing.md)

Also, when you need them: [memory inside an application](./docs/getting-started/first-agent.md), [task inboxes](./docs/features/tasks-and-decisions.md), [runs](./docs/use-cases/runs-and-pr-history.md), and [coding-agent cost](./docs/use-cases/coding-agent-cost.md) as measured below. Runbooks and lessons becoming sourced answers is the [knowledge factory](./docs/use-cases/knowledge-factory.md). The correction loop on that path is the roadmap item above.

Every use case, and when another tool fits better: [use cases](./docs/use-cases/index.md).

## When Loom does not fit

Your orchestration runs the agents, tests and approvals. Offering a tool does not guarantee the model uses it. Loom is not an in-process library for one agent's short-lived memory, and it is not an agent framework. [When it does not fit](./docs/getting-started/overview.md#when-it-does-not-fit)

<p>
  <img src="./docs/assets/screenshots/code-callers.webp" width="32%" alt="A repository's Explore tab: a function with its definition and callers">
  <img src="./docs/assets/screenshots/memory-linked-code.webp" width="32%" alt="A memory's detail: one linked definition current, one changed since a commit">
  <img src="./docs/assets/screenshots/document-search.webp" width="32%" alt="Library search: passages cited by document, revision and lines">
</p>

## Measured results

| Evaluation                     | With Loom | Without Loom | Efficiency gain                    | Scope                              |
| ------------------------------ | --------- | ------------ | ---------------------------------- | ---------------------------------- |
| Coding-agent answer quality    | **0.84**  | 0.78         | **20% lower** model cost           | 24 questions × 3 paired runs       |
| Coding-agent file localization | **96.4%** | 91.4%        | **21% lower** model cost           | 36 questions × 10 paired runs      |
| Memory vs full-history answers | **94%**   | 90%          | **91% fewer** reader prompt tokens | 100 paired LongMemEval-S questions |

Both coding setups use Claude Code (`claude-sonnet-5`) on the ClickHouse codebase; cost is the whole session's model bill, excluding Loom's server-side model calls, hosting and indexing. Answer quality measures coverage of a verified answer's key points, with a contradiction penalty. File localization counts whether the right file is among the up to three files the agent is asked to name at the end of its answer.

The memory row compares retrieved memories with full conversation history using the same `gpt-5` reader. Token savings exclude memory construction; the 94% vs 90% accuracy difference is descriptive, not statistically established.

**Separately, Loom's `memory.ask` configuration scored 96.6% answer accuracy on all 500 LongMemEval-S questions.** This is a product evaluation with its own configured answer models, not the fixed-reader comparison above.

On SWE-bench Verified, `code.search` hit@10 is 82% on 200 issues. That number is file localization, not issue resolution. BM25 over every indexed file is 57%. BM25 over `.py` files only is 79%, and the paired gap is not distinguishable. [SWE-bench Verified file localization](./docs/benchmarks/results.md#swe-bench-verified-file-localization)

Results are specific to the tested workloads.

[Protocols and reproducible artifacts](./docs/benchmarks/results.md) · [detailed results](#benchmark-details) · [evaluate on your workload](./docs/getting-started/evaluate.md)

## Get started

### 1. Choose your Docker setup

- **Personal use, the default.** No login, localhost-only access, namespace `dev/local`. One person can connect several agents. The install command is in [Try it](#try-it).
- **Team use.** Authenticated accounts and namespace access controls. [Start in multi-user mode from the first boot](./docs/getting-started/quickstart.md#start-in-multi-user-mode). Keep a shared server on TLS. [Deployment](./docs/operations/deployment.md#identity-modes)

The installation lives in `~/.loom` (`LOOM_INSTALL_DIR` chooses another directory). Running the install command again upgrades in place and keeps your `.env`. You can [switch an existing installation to multi-user without deleting its data](./docs/getting-started/quickstart.md).

### 2. Configure models and API keys

**The stock installation boots without keys or network.** Storage, the dashboard, structural code indexing and semantic search work, on a small local embedding model the image carries. The fake LLM gives no generated answers.

| Component  | Configure for real use                             | Without configuration                                                       |
| ---------- | -------------------------------------------------- | --------------------------------------------------------------------------- |
| Embeddings | Provider, embedding model, dimensions and API key. | `local` (bge-small on CPU): semantic retrieval, weaker than a hosted model. |
| LLM        | Provider, model and API key.                       | `fake-echo-1`: no meaningful extraction, summaries or answers.              |

Open **Settings → Models & keys**, choose both providers and models, enter their keys, then click **Test & apply**. No Docker restart is needed; changing the embedding space rebuilds the existing index.

**One OpenAI API key can serve both roles.** Claude needs a separate embedding provider. OpenAI, Gemini and OpenAI-compatible embedding endpoints are supported.

To set them in `~/.loom/.env` instead, then recreate the server:

```bash
docker compose --project-directory "$HOME/.loom" up -d --force-recreate loom
```

A key alone does not change the pinned models. Set the provider and model too. Saved dashboard settings take precedence over `.env`. [Models and keys](./docs/getting-started/models-and-keys.md)

Every other setting, with its default, is in [`loom.example.yaml`](./loom.example.yaml). Set `LOOM_<NAME>` in `~/.loom/.env`, or a `live` setting while Loom runs: `loom settings set <name> <value>`. [How settings are read](./docs/operations/deployment.md#how-settings-are-read) · [runtime settings](./docs/operations/runtime-settings.md)

### 3. Connect your agents

If the installer connected your agent, skip the commands below. On the machine running a personal installation, the plugins need no token:

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Start a new session; the first one connects to `http://localhost:7777`. In Codex, run `codex` interactively once and approve the plugin's hooks; until then only the tools work. Tell the agent something worth keeping, then ask about it in the next session.

Cursor lists Loom as a [plugin](https://cursor.com/marketplace/clickhouse/clickhouse-loom) and an [MCP server](https://cursor.com/marketplace/mcp/loom). For a team marketplace on a Teams or Enterprise plan, a team admin can also import this repository; its [Cursor plugin](./docs/features/integrations/cursor.md#plugin) installs the MCP entry and Loom's skills. On the machine running a personal installation, the button below adds the [local MCP entry](./docs/features/integrations/cursor.md#mcp-tools), which needs no token:

[![Add Loom to Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

In VS Code, check for or [add Loom in Copilot](./docs/features/integrations/vscode.md#check-for-an-existing-entry) from the session's MCP settings. On the machine running a personal installation, the buttons below add a local entry to the editor profile, which needs no token:

[![Add Loom to VS Code](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![Add Loom to VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

Gemini CLI installs an extension with MCP tools and skills, and no hooks. [Gemini CLI](./docs/features/integrations/gemini-cli.md)

For a team server, pass `--config "server_url=https://<loom>/mcp?toolset=coding&schema_profile=plugin" --config token=…` to Claude Code, or point Codex at it as described in [connect a coding agent](./docs/getting-started/connect-a-coding-agent.md). Create tokens in **Settings → Tokens**.

## Why Loom

- **The lesson stays attached to the code.** Who wrote it is stored, version history and conflict review make a correction traceable, and a namespace can be rolled back. [Memory](./docs/concepts/memory.md)
- **The code index returns a place in the tree.** Definitions, callers, change impact, the commit the index was built from. [Code index](./docs/features/code-index/overview.md)
- **A search can abstain.** Memories, documents and tracker records the caller may read, each hit with its source. Low-confidence retrieval can abstain. [Retrieval](./docs/concepts/retrieval-and-ranking.md)
- **Handoffs outlive the session.** Task inboxes with leases, retries and outcomes. The agents do the work. [Task queues](./docs/features/tasks-and-decisions.md)
- **The data stays yours to delete.** Namespace access, retention, audit and verified erasure. [Security](./docs/architecture/security.md)

A markdown file is not rechecked when the function changes. A memory row with no code link is not rechecked either. A code index finds the file and does not store the lesson. Loom stores the lesson, links it when the name matches one definition, and flags it when that definition changes. The same server searches the code and the docs. Named tools, each fact cited from that tool's own repository or docs: [compare memory tools for coding agents](./docs/guides/compare-coding-agent-memory.md).

## Integrations

| Integration                                                                                                                                                                                                                                                                                                                                | What it connects                                                              |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------- |
| [Claude Code](./docs/features/integrations/claude-code.md), [Codex](./docs/features/integrations/codex.md), [Cursor](./docs/features/integrations/cursor.md), [Gemini CLI](./docs/features/integrations/gemini-cli.md) and [other MCP clients](./docs/features/integrations/mcp-clients.md) ([all](./docs/features/integrations/index.md)) | Memory and the code index in the agent you already run.                       |
| [Python](./docs/reference/python-sdk.md), [TypeScript](./docs/reference/typescript-sdk.md), [Rust](./docs/reference/rust-sdk.md), [Go](./sdk/go/README.md), [.NET](./sdk/dotnet/README.md) and [HTTP](./docs/reference/operations.md)                                                                                                      | Your own agents and applications.                                             |
| [Langfuse](./docs/features/integrations/langfuse.md)                                                                                                                                                                                                                                                                                       | Request traces, model costs, retrieval scores and prompt-version attribution. |
| [ClickStack / HyperDX](./docs/features/integrations/clickstack.md)                                                                                                                                                                                                                                                                         | OpenTelemetry traces, logs and metrics in ClickHouse.                         |

Langfuse and ClickStack are optional. They are not services in the Docker stack.

## Benchmark details

| Evaluation                                            | Result                                                                                             |
| ----------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| LongMemEval-S evidence retrieval (500 questions)      | **98.6%** of questions with at least one supporting session in the first 30 memories.              |
| LongMemEval-S fixed `gpt-5` reader (500 questions)    | **92.0%** answer accuracy from the top 200 memories.                                               |
| LoCoMo (all 10 conversations)                         | **89.6%** answer accuracy; **90.8%** correct abstentions on adversarial questions.                 |
| MemoryAgentBench fact-question sample (500 questions) | **99.0%** SubEM; **95.7%** token-overlap F1 on generated answers.                                  |
| Conceptual code search (36 questions)                 | Gold-file recall **91.2%** at 5 / **97.2%** at 10; MRR **0.91**.                                   |
| SWE-bench Verified file localization (200 issues)     | Issues with a changed file in the first 10: **82%** vs **57%** for BM25; **76.5%** in the first 5. |
| Tracker duplicate detection (104 pairs)               | Recorded older duplicate ranked first **87.5%** of the time.                                       |

These measure different tasks, not one aggregate score. SWE-bench measures file localization, not issue resolution. The 82% row is BM25 over every indexed file. BM25 over `.py` files only is 79%, and that paired gap is not distinguishable. The [results ledger](./docs/benchmarks/results.md) includes scoring definitions, small-sample evaluations, weaker and negative findings, and the full protocols, models and artifacts.

[Methodology](./docs/benchmarks/methodology.md) · [coverage and known gaps](./docs/benchmarks/coverage.md) · [run the benchmarks](./docs/benchmarks/running.md)

## Documentation and contributing

[Documentation](https://loom.clickhouse.com/docs) · [prerequisites](./docs/getting-started/overview.md#prerequisites) · [deployment](./docs/operations/deployment.md) · [FAQ](./docs/faq.md) · [contributing](./CONTRIBUTING.md) · [security reporting](./SECURITY.md) · [`llms.txt`](https://loom.clickhouse.com/docs/llms.txt) · [`llms-full.txt`](https://loom.clickhouse.com/docs/llms-full.txt)

The captures above were recorded against a quickstart server with the scripts in [`docs/assets/readme/scripts`](./docs/assets/readme/scripts) and the tapes in [`docs/assets/readme/tapes`](./docs/assets/readme/tapes).

Apache-2.0 · [License](./LICENSE) · [Notice](./NOTICE)
