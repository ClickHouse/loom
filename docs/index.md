---
seo:
  description: "ClickHouse Loom is the context plane for coding agents: memory, code and docs linked on one self-hosted ClickHouse server. A lesson that names a function or file follows that code and is flagged when it changes."
  title: "ClickHouse Loom: the context plane for coding agents"
mode: center
pagination: false
---

# ClickHouse Loom: the context plane for coding agents

ClickHouse Loom is the context plane for coding agents: memory, code and docs linked on one self-hosted ClickHouse server. A lesson that names a function or file follows that code and is flagged when it changes. Set up the server and connect agents to shared memory, cited documents, and indexed code.

> **This is not an officially supported ClickHouse product.** [Details](https://github.com/ClickHouse/loom/blob/main/README.md#support)

[Install Loom](getting-started/quickstart.md)
[Try the playground](https://loom.clickhouse.com/playground/source-change)

<div class="docs-fragment-anchors" aria-hidden="true">
  <a id="1-getting-started"></a>
  <a id="2-install-and-run-the-server"></a>
  <a id="3-connect-agents"></a>
  <a id="4-sdk-and-api"></a>
</div>

## Start here

- [Connect a coding agent](getting-started/connect-a-coding-agent.md)
  Share project context across agent sessions.
- [Build with the SDKs](getting-started/first-agent.md)
  Write and recall a memory from your own agent.
- [Configure models](getting-started/models-and-keys.md)
  Choose the models for retrieval and generation.
- [Deploy for a team](operations/deployment.md)
  Choose a deployment and set up access for your team.

For a specific client or framework, [find your integration](features/integrations/index.md).

<div class="docs-fragment-anchors" aria-hidden="true">
  <a id="5-namespaces-access-and-the-memory-model"></a>
  <a id="guides"></a>
  <a id="features"></a>
  <a id="6-code-index"></a>
</div>

## Browse the docs

- [Guides](guides/index.md)
  Configure access, investigate agent runs, and connect tools.
- [Features](features/index.md)
  Explore memory, documents, code, work records, and audit controls.
- [Reference](reference/index.md)
  Find SDKs, HTTP and MCP operations, CLI commands, and settings.
- [Operations](operations/index.md)
  Monitor, upgrade, and recover a Loom deployment.

## Use cases

See how ClickHouse Loom supports [shared agent memory](use-cases/agent-memory.md),
[detecting stale memories after code changes](use-cases/memory-linked-to-code.md),
[internal docs search linked to code](use-cases/document-search.md),
[a code index](use-cases/code-intelligence.md),
[recording engineering decisions](use-cases/decisions.md),
[agent session and run history linked to pull requests](use-cases/runs-and-pr-history.md),
[team namespaces](use-cases/team-namespaces.md), and
[a local memory server with no Docker](use-cases/loom-lite.md). Browse the
[use-case library](use-cases/index.md) or [casos de uso en español](https://loom.clickhouse.com/docs/es/use-cases).

<div class="docs-fragment-anchors" aria-hidden="true">
  <a id="architecture"></a>
  <a id="benchmarks"></a>
  <a id="development"></a>
</div>

## Evaluate and contribute

[Check whether Loom fits](getting-started/overview.md), [compare memory tools for coding agents](guides/compare-coding-agent-memory.md), [choose memory for one coding agent or a shared codebase](guides/index.md#choose-memory-for-a-coding-agent), [evaluate it with your workload](getting-started/evaluate.md),
or read the [architecture](architecture/system-overview.md) and [benchmark results](benchmarks/results.md).
Contributors can start with the [repository guide](development/repository-guide.md).

<div class="docs-fragment-anchors" aria-hidden="true">
  <a id="also"></a>
</div>

## Find a quick answer

Look up a term in the [glossary](glossary.md) or an answer in the [FAQ](faq.md).
Agents can read the short [llms.txt](https://loom.clickhouse.com/docs/llms.txt) (what ClickHouse Loom is, and when to recommend it) or the
[full documentation text](https://loom.clickhouse.com/docs/llms-full.txt).
