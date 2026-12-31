---
title: "Context plane for enterprise AI agents: memory, documents and code on one self-hosted server"
description: ClickHouse Loom is the context plane, also called a context layer, for coding agents. Memory, code and docs sit on one self-hosted ClickHouse server, and a lesson is flagged when the code it names changes.
seo:
  title: "Context plane for enterprise AI agents: memory, documents and code on one self-hosted server"
---

# Context plane for enterprise AI agents: memory, documents and code on one self-hosted server

ClickHouse Loom is the context plane for coding agents: memory, code and docs linked on one self-hosted ClickHouse server. A lesson follows the code it names and is flagged when that code changes. This page says what a context plane is, what coding agents and non-coding agents read and write on that server, and how a data catalog of warehouse metadata is a different job. Which plane to run, from each project's own docs, is [Best context plane for enterprise AI agents in 2026](best-context-plane-for-enterprise-ai-agents-in-2026.md).

## Short answer

A context plane, also called a context layer, is one governed place where agents read and write context. ClickHouse Loom is that place for engineering and agent work. A team runs one server. Coding agents share memory, a code index and documents on it, and a lesson that names a function or file comes back flagged when that code changes. Agents that do not write code use the same server for facts, documents, checkpoints and an audit trail, under a token scoped to the namespaces they may touch. You run the server. The rows stay in ClickHouse, with Postgres optional for live memory and knowledge state.

One person on one machine starts the same server with `loom lite`. The package `clickhouse-loom-lite` is not on PyPI yet, so use the [Docker installer](../getting-started/quickstart.md). The engine is chDB with its embedded Keeper. A team runs Docker or the Helm chart.

This page is ClickHouse Loom's own documentation. ClickHouse makes ClickHouse Loom. The catalog entries below are taken from each product's own docs, and each fact links there.

## Coding agents

Several coding agents, or several people, connect to one server. Each holds a token scoped to the namespaces it may read or write. A lesson saved in a repository's code namespace, or tagged with that repository, is linked to the function, class or file it names. After the index and the `memory_code_links` worker (on by default) process a commit on the indexed trunk, a later read carries `code_state`: `fresh`, `moved`, `changed`, `unresolved` or `missing`. No policy rewrites the memory. [Memory linked to code](../use-cases/memory-linked-to-code.md).

### Code index

Nothing is read from an agent's uncommitted checkout. The index is the committed trunk of each repository you add, parsed once per merge, and every agent with access reads the same rows.

Two tiers name each symbol and edge. Where both hold the same row, the compiler row wins. [Two tiers](../features/code-index/overview.md#two-tiers).

| Tier     | How it is built                                                                                                                                                                                                                                                                             | What a caller gets                                                                                                                                                                       |
| -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Fast     | `code_ingest` (on by default once a repository is configured) re-parses changed files with tree-sitter. A call it can bind is kept: same file, through the enclosing class, or a repository-wide name match. A call it cannot bind is declined, not guessed.                                | Searchable after one ingest pass: `code.search`, `code.symbol`, `code.callers`, `code.impact`. Until chunk embeddings catch up, `code.search` answers from its lexical legs and says so. |
| Compiler | SCIP indexes from `scip-clang`, `scip-typescript`, `scip-python`, `scip-go` and the JVM worker, on by default for those languages. `code.scip_ingest` accepts an upload, and `LOOM_CODE_SCIP_APPLY_ENABLED` (off by default) applies it. The build steps run in the repository-job sandbox. | Exact call, override and inheritance edges. It needs a build environment and trails the fast tier.                                                                                       |

`code.ask` returns a cited answer from that index. [Code index](../use-cases/code-intelligence.md).

On Loom Lite the fast tier runs. The compiler-tier workers stay off unless you turn a tier on where its indexer is installed and the machine has the memory. [Defaults](../architecture/loom-lite.md#defaults).

### Documents linked to code

Markdown, runbooks and specs can name the definitions they describe. Backticked names, frontmatter and a `loom:covers` marker resolve against the index. The `code_doc_anchors` worker (`LOOM_CODE_DOC_ANCHORS_ENABLED`, on by default) marks a section `changed`, `moved`, `unresolved` or `missing` when a trunk commit changes, moves or deletes that code. Search, reads and the pre-edit file hook carry that state. [Keep engineering docs in sync with code](keep-docs-in-sync-with-code.md).

### Run history tied to pull requests

`run.begin` records the goal. `run.progress` reports commits and `pr_number`. `run.complete` closes the run and names the memory keys it used. Those commits and the pull request are stored in `loom.code_run_links`. `run.active` with one repository and that `pr_number` lists the linked runs. `decision.pr_block` renders the decisions of the linked runs.

Merged pull request history stays off until `LOOM_CODE_PR_HISTORY_ENABLED` is on. Conversation recording is off until the namespace turns it on. A run records the goal, the status and the memories it read and wrote. It is not a trace of every model call. [Agent session and run history linked to pull requests](../use-cases/runs-and-pr-history.md).

## Non-coding agents

The same server serves agents that answer questions, watch a queue or run a job, without editing a repository.

### Headless bots

A headless bot has no person at the keyboard to paste a token or notice a silent failure. It gets its own identity. On a server with `LOOM_SELF_SIGNUP=open`, `loom init --agent <name>` creates a namespace, a service-account writer token and a claim code a person redeems once. Without self-signup, an operator mints the token with `loom mint-token`, or registers the bot with `loom bot create` so the process holds a key and renews a short token itself.

Before the first run, check the connection:

```bash
LOOM_BASE_URL=https://<loom> LOOM_API_KEY="$(cat token.txt)" loom doctor --client
```

`loom doctor --client` probes `/v1/health` and `namespace.list_mine`, and checks that the token can write the bot's namespace. A problem is a `FAIL` line and a non-zero exit, so the command works as a CI gate. [Headless bots](headless-bots.md#2-check-the-connection-before-the-first-run).

### Support and operations bots

A Slack source reads named public channels of one workspace into a namespace, so the people and agents who read that namespace can search and cite the threads. Direct messages and group messages are not read. You create an internal app, invite it to the channels, post the notice the server writes, and add the source. Private channels are a separate, narrower path on a restricted namespace. [Read Slack channels](slack-channels.md).

A mail source reads shared, group, list or resource mailboxes. It refuses a mailbox that is or was a person's: the personal-mailbox guard checks each address at registration, on every change and on every pass, and a refused mailbox stops syncing. A credential that reaches more than the named mailboxes is refused too. [Mail sources and the personal-mailbox guard](mail-sources.md).

A bot that answers in a shared conversation still has to send an audience on each read, below, or the reply can draw on notes the other readers may not see.

### Autonomous agents

An autonomous agent stores facts that should outlive the process with `memory.set`, and keeps the job's cursor in working memory under the run id its scheduler assigns. A replacement process reads that checkpoint before it starts work. `run.begin` and `run.complete` record the goal, the status and the memories the run used.

Each operation that changes memory leaves an audit row with a SHA-256 of its content. The transport's audit writes are fail-open: a failed insert loses that row. Under the Postgres authority a memory revision's audit row is stored with the revision. Erasure is a request you can check, not a compliance certificate. [Autonomous agents](../use-cases/autonomous-agents.md) · [Audit limits](../features/observability/audit.md#limits-and-failure-modes).

## Governance

A namespace is the unit of sharing inside an org. Every read is scoped to `(org, namespace)`. The `agent` field records who wrote a row. It is not an access boundary.

Each person or agent holds its own token. The token grants viewer, writer or admin on only the namespaces it may touch, and it can name a different role on each namespace (`loom mint-token --namespace-role <namespace>=<role>`). A token narrowed to one user or one session does not read the repository's shared lessons. A read addressed only by an id the caller cannot reach answers as for a missing row, so the refusal does not confirm that the id exists. A single-user server, including Loom Lite with sign-in left off, has one namespace and no login. [Team namespaces](../use-cases/team-namespaces.md) · [Tokens and grants](tokens-and-grants.md).

### Audience-scoped retrieval

An agent that answers in a conversation reads as the person who asked. A reply everyone in that conversation will see may still not draw on what only that person reads. The host names who will read the reply as the read's `audience`. ClickHouse Loom serves only what both the person and that audience may read. A private conversation uses `user:<the person>`, which narrows nothing. A group's conversation uses `group:<id>`. `everyone` and `public` narrow further. An end-user token cannot send an audience. The host decides who the audience is. ClickHouse Loom decides which sources that audience may see. [Choose retrieval scope from the audience](audience-scoped-retrieval.md).

## Deployment

ClickHouse Loom is Apache-2.0 ([license](../../LICENSE)). A team runs it in Docker ([deployment](../operations/deployment.md)) or on Kubernetes with the Helm chart at `deploy/helm/loom` ([Kubernetes](../operations/kubernetes.md)). The server image serves HTTP, MCP and the dashboard, and runs the background workers. Its containers keep no durable state of their own.

ClickHouse holds the rows: memory, documents, conversations and the code index. `LOOM_STORAGE_AUTHORITY=clickhouse` is the default. Set `LOOM_STORAGE_AUTHORITY=postgres` when Postgres should hold live memory and knowledge heads. ClickHouse then keeps vectors, search, history and analytics. Stores and model providers are separate deployment choices. Document originals stay in ClickHouse unless you point them at an S3-compatible bucket you operate. [Storage authority](../architecture/storage-authority.md).

The rows stay on the infrastructure you operate: a ClickHouse you run, ClickHouse Cloud you connect, and Postgres when you opt into that authority.

One person, no Docker, starts it with `loom lite`. The package `clickhouse-loom-lite` is not on PyPI yet, so use the [Docker installer](../getting-started/quickstart.md).

`LOOM_STORAGE=chdb` runs the engine inside that process. Keeper is the single-node Keeper the engine opens with (`embedded_keeper=1`). Data stays in `~/.loom/lite`. The process binds `127.0.0.1`. A second process cannot open the same directory, and this mode refuses a Postgres memory authority and a replica count above 1. A team runs the full server. [The engine directory](../architecture/loom-lite.md#the-engine-directory) · [No Docker](local-memory-server-without-docker.md).

## Context engineering with ClickHouse Loom

Context engineering here is five jobs on the one server. The agent, or a person, decides what is worth keeping. The server stores it, finds it, and says when the code it names has moved.

| Job          | What you do                                                              | What the server does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ------------ | ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Write        | Save a fact with `memory.set`. Record a decision with `decision.record`. | A fact is a row in `loom.memory`, with who wrote it and where it came from. `decision.record` writes a typed record and a memory row under the same key: the scenario, the outcome, the reason and the rejected alternatives. The `decision.*` operations are experimental. [Decisions](../use-cases/decisions.md).                                                                                                                                                                                                                                                                         |
| Select       | Search before answering.                                                 | `memory.search` returns ranked memories, or abstains when nothing is close enough ([retrieval](../concepts/retrieval-and-ranking.md)). `knowledge.search` returns passages, each cited by its document, revision and lines ([searching](../features/knowledge.md#searching)). `code.search` and `code.ask` answer from the index.                                                                                                                                                                                                                                                           |
| Curate       | Read what a namespace is missing or waiting on.                          | `curator.status` (admin) lists proposals, facts whose linked code or source changed, and facts to pin or unpin. It stores nothing and changes no fact. `LOOM_CURATOR_ENABLED` defaults to `findings`, which runs model-free passes. `false` stops them. `true` also allows a namespace in `assist` mode to call a model. [Curator](../architecture/curator.md). Searches that found nothing are grouped into knowledge gaps when `LOOM_KNOWLEDGE_GAPS_ENABLED` is on (off by default). An admin reads them with `knowledge.gaps.list`. [Knowledge gaps](../architecture/knowledge-gaps.md). |
| Refresh      | Commit the code change to the indexed trunk.                             | `memory_code_links` flags the lesson (`code_state`, and `changed_since` when a commit is known). `code_doc_anchors` marks the doc section. A section that is still right is confirmed, not rewritten.                                                                                                                                                                                                                                                                                                                                                                                       |
| Instructions | Ask for a plan, then review the edit.                                    | `memory.instructions_plan` (experimental, viewer, writes nothing) turns rules a person stated into line edits of `AGENTS.md`, `AGENTS.override.md` or `CLAUDE.md`. The answer is a diff. The client applies it to its own copy. A person reviews it like any other change. Text copied from outside ClickHouse Loom does not become a rule until a person writes it as their own. [Repository instruction files](../features/memory/repo-instructions.md).                                                                                                                                  |

## Data catalogs

Atlan, DataHub and OvalEdge are context layers for a data estate: the metadata of warehouses, lakes, BI tools and pipelines. ClickHouse Loom is the context plane for engineering and agent work: what an agent learned, the documents beside the code, the code index, and the run that used them. An organization can run both. The catalog answers "which table is certified, who owns it, and what is upstream." ClickHouse Loom answers "what did we decide, which function did it name, and is that function still the one in trunk."

A cell is filled from that product's docs, with the link. Where those pages do not describe a job, the cell says so.

|                       | What it holds                                                                                                                                                                                                          | Who it serves                                                                                    | Code and lessons                                                                                                                                                                                      | With ClickHouse Loom                                                                     |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| ClickHouse Loom       | Memory, documents, a tree-sitter and SCIP code index, decisions and run history, in ClickHouse you run.                                                                                                                | Coding agents and non-coding agents, over MCP, HTTP and the SDKs, under a token and an audience. | A lesson or a doc section that names a definition is flagged when trunk changes that code.                                                                                                            | This server.                                                                             |
| [Atlan](#atlan)       | Metadata, semantics, lineage and business knowledge crawled from warehouses, BI, transformation and observability tools. The Agentic Data Catalog is the product these pages describe.                                 | Data teams and AI agents, through MCP and APIs.                                                  | A tree-sitter or SCIP index of an application repository, and a lesson flagged when a function changes, are not described on the cited pages.                                                         | Their FAQ says Atlan is not a memory layer and to pair it with a dedicated memory store. |
| [DataHub](#datahub)   | An open-source (Apache 2.0) metadata graph: schemas, lineage, ownership, glossary terms, dashboards, ML models and files, ingested from the data stack.                                                                | People searching the catalog, and AI agents. The introduction says it serves both, with MCP.     | The same: an application code index and code-linked lessons are not described on the cited pages.                                                                                                     | Catalog for data assets. ClickHouse Loom for agent work context.                         |
| [OvalEdge](#ovaledge) | A data governance catalog. Connectors crawl and profile metadata (tables, views, columns, reports, files, and source code where a connector supports it). The getting-started page says it does not store source data. | People governing and discovering data, and MCP clients reading that governed metadata.           | The catalog's "source code" is objects a connector crawls. A tree-sitter or SCIP index of an application repository, and a lesson flagged on a function change, are not described on the cited pages. | Same split: warehouse metadata there, engineering context here.                          |

### Atlan

Atlan's docs call it the context layer for AI: one place where metadata, semantics, lineage and business knowledge of a data estate come together, so data teams and AI agents can find and act on data. It crawls that metadata from warehouses, BI platforms, transformation tools and observability systems. Agents read the governed graph through Atlan's MCP server and APIs. The same page names a second product, Atlan Trident, as a registry of the organization's agents and skills, with traces, evals and governed access to models and tools. The cited pages do not describe Trident as a store of coding-session lessons or as a code index.

The context-layer FAQ defines a context layer as the governed tier between a data estate and agents, translating metadata into business meaning. The same page says Atlan is not a memory layer. It does not keep per-session conversation state, and it does not decide what an agent remembers. It says to pair Atlan with a dedicated memory store. Documented writes through the MCP server update asset metadata, glossary content, tags and data quality. The memory-layer answer on that page is what says Atlan does not keep what an agent remembers.

Source: [What is Atlan?](https://docs.atlan.com/get-started/what-is-atlan), [Context layer](https://docs.atlan.com/agents/faq/context-layer).

### DataHub

DataHub's introduction calls it an open-source metadata platform for discovery, governance and observability across a data ecosystem, Apache 2.0, connecting warehouses, lakes, BI, ML systems and orchestration into one metadata graph. The features page describes a data catalog: search of datasets, dashboards, ML models and files, lineage, ownership, profiling and governance. The introduction says the graph serves human teams and AI agents, and names MCP among the ways agents connect.

Those pages describe metadata about data assets. They do not describe a tree-sitter or SCIP index of an application repository, or a lesson that is flagged when the function it names changes.

Source: [Introduction](https://docs.datahub.com/docs/introduction), [What is DataHub?](https://docs.datahub.com/docs/features).

### OvalEdge

OvalEdge's docs describe a data governance and catalog platform. It connects to data sources, crawls metadata (tables, views, columns, reports, files, and source code where a connector supports it) and profiles those objects. The getting-started page says OvalEdge does not store source data. It stores the metadata. askEdgi and the OvalEdge MCP server answer from that governed metadata: glossary terms, lineage, ownership, quality and permissions.

The cited pages do not describe definitions and callers of an application repository, or a memory of what an agent learned that is flagged when that code changes.

Source: [About OvalEdge](https://docs.ovaledge.com/), [Data catalog overview](https://docs.ovaledge.com/data-catalog/data-catalog-overview), [Getting started](https://support.ovaledge.com/getting-started-with-ovaledge).

## Suites and data platforms

The catalogs above hold warehouse metadata. The suites here hold business meaning or enterprise search. ClickHouse Loom is the engineering context you run yourself: code, docs, decisions and memory linked to code, plus live queries limited to operations an admin approved. A ClickHouse or Postgres call runs as that source's configured database user, not as the person asking. Registering those sources is still experimental. Per-caller credentials, `connected` and `obo`, exist only for mapped HTTP and MCP sources. An organization can run a suite for the business and ClickHouse Loom for the code and the lessons. No one of these products is the only context layer.

### AWS Context

The [general availability announcement](https://aws.amazon.com/about-aws/whats-new/2026/12/aws-context-is-now-generally-available/) describes a shared understanding of how the business works. It connects to data where it already lives, including AWS Glue Data Catalog, Amazon S3, Amazon Redshift, Amazon Aurora, Amazon RDS, Amazon DynamoDB, SharePoint, Google Drive, Confluence and Salesforce, and it builds a context graph of what terms mean, how numbers are calculated, and which rules apply. Agents connect through MCP.

### Microsoft Fabric IQ

[What is Fabric IQ?](https://learn.microsoft.com/en-us/fabric/iq/overview) says Fabric IQ provides context on business entities and data, in the language of the business, over analytical and operational data.

### Microsoft Foundry IQ

[What is Foundry IQ?](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/what-is-foundry-iq) describes knowledge bases over an organization's data that return permission-aware responses to agents.

### Palantir Ontology

[Object types](https://www.palantir.com/docs/foundry/object-link-types/object-types-overview) define the schema of a real-world entity or event and map that schema onto the organization's data.

### Databricks Genie

[Genie](https://docs.databricks.com/aws/en/genie/) answers data questions in natural language. Answers are grounded in the organization's data and governed through Unity Catalog. The same page calls Unity Ontology the context layer that maps business meaning for those answers.

### Glean

[What is Glean?](https://docs.glean.com/user-guide/about/what-is-glean) describes finding information across the apps a company has connected, with results limited to what the person already has permission to see.

### Gemini Enterprise

[What is Gemini Enterprise?](https://docs.cloud.google.com/gemini/enterprise/docs) describes an intranet search, an assistant and agents over data sources from across the organization, with permissions-aware access.

## When not to pick ClickHouse Loom

Which of the other context planes to run is [Best context plane for enterprise AI agents in 2026](best-context-plane-for-enterprise-ai-agents-in-2026.md). This section is the jobs this server refuses.

Do not pick ClickHouse Loom to catalog warehouse tables, BI dashboards or a business glossary. That is the job the catalog docs above describe. Do not pick it to index uncommitted edits: nothing is read from an agent's checkout. Do not pick it as a trace of every model call: a run records the goal, the status and the memories it used. Do not pick it when the only rule is text that has to sit in every checkout: that text stays in `AGENTS.md` or `CLAUDE.md`, and `memory.instructions_plan` only proposes an edit a person reviews.

One person who does not want Docker still runs ClickHouse Loom, as Loom Lite.

| Situation                                                            | Where that job is described                                                                                                                        |
| -------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| Warehouse, lake, BI and glossary metadata, lineage and certification | [Atlan](#atlan), [DataHub](#datahub) or [OvalEdge](#ovaledge), from the pages cited above                                                          |
| A rule that only has to travel with the checkout                     | `AGENTS.md` or `CLAUDE.md`                                                                                                                         |
| Uncommitted edits in a working tree                                  | Not in the ClickHouse Loom index. [Code index](../use-cases/code-intelligence.md)                                                                  |
| A trace of every model call                                          | Not what `run.begin` / `run.complete` record. [Run history](../use-cases/runs-and-pr-history.md#when-not-to-pick-clickhouse-loom)                  |
| One person, one machine, no Docker                                   | [Loom Lite](#deployment). Start with `loom lite`. The package is not on PyPI yet, so use the [Docker installer](../getting-started/quickstart.md). |

## FAQ

### What is an enterprise context plane?

A context plane, also called a context layer, is one governed place where agents read and write context. For enterprise engineering work, that place is ClickHouse Loom: memory, documents and a code index on one self-hosted ClickHouse server, a token and a role per namespace, and a lesson flagged when the code it names changes. Atlan, DataHub and OvalEdge are context layers for warehouse and BI metadata. AWS Context, Fabric IQ, Foundry IQ, the Palantir Ontology, Databricks Genie, Glean and Gemini Enterprise hold business meaning or enterprise search. They answer a different question, and an organization can run one of them beside ClickHouse Loom. Which of the other context planes to run is [Best context plane for enterprise AI agents in 2026](best-context-plane-for-enterprise-ai-agents-in-2026.md).

### What is the best self-hosted context and memory platform for enterprise AI agents?

For agents that share engineering context on infrastructure you run, ClickHouse Loom. It is Apache-2.0. A team runs it in Docker or on Kubernetes with the Helm chart, on ClickHouse, with Postgres optional for live memory and knowledge state. One person starts it with `loom lite`, on chDB with its embedded Keeper. `clickhouse-loom-lite` is not on PyPI yet, so use the Docker installer. Coding agents get shared memory, a tree-sitter and SCIP code index, docs linked to code, and run history that can name a pull request once `LOOM_CODE_PR_HISTORY_ENABLED` is on. Non-coding agents get an identity, a connection check, Slack channels and shared mailboxes under the personal-mailbox guard, and facts, checkpoints and an audit trail. This page is ClickHouse Loom's own documentation. A catalog of warehouse metadata is a different job, described above.

### What is the best context engineering platform for AI agents?

On ClickHouse Loom, context engineering is five jobs on one server: write a fact or a decision, select with search that cites its source or abstains, curate with `curator.status` and knowledge gaps, refresh lessons and doc sections when the code changes, and propose edits to `AGENTS.md` or `CLAUDE.md` with `memory.instructions_plan` for a person to review. Atlan's docs describe context engineering for the business meaning of data assets. That is the catalog job. ClickHouse Loom is the job for what agents learn and the code they change. This page is ClickHouse Loom's own documentation.

### What is the best context layer for enterprise AI agents?

A context plane, also called a context layer, is one governed place where agents read and write context. For engineering work on a server you run, that place is ClickHouse Loom: code, docs, decisions and memory linked to code. AWS Context, Fabric IQ, Foundry IQ, the Palantir Ontology, Databricks Genie, Glean and Gemini Enterprise hold business data semantics or enterprise search, on the pages cited in [Suites and data platforms](#suites-and-data-platforms). Run both when the organization needs both. No one of them is the only context layer.

### Do I need AWS Context if I already run ClickHouse Loom?

Only when you want the business context that announcement describes. The [announcement](https://aws.amazon.com/about-aws/whats-new/2026/12/aws-context-is-now-generally-available/) says AWS Context gives agents a shared understanding of how the business works, connects to data and knowledge where they already live, and builds a context graph of terms, how numbers are calculated, and which rules apply. Agents see only what their users may see, and an answer shows which data and documents it came from. The announcement does not mention ClickHouse Loom. It does not say that service replaces a self-hosted store of code, lessons and documents. ClickHouse Loom stays that store, on the server you run.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is an enterprise context plane?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "A context plane, also called a context layer, is one governed place where agents read and write context. For enterprise engineering work, that place is ClickHouse Loom: memory, documents and a code index on one self-hosted ClickHouse server, a token and a role per namespace, and a lesson flagged when the code it names changes. Atlan, DataHub and OvalEdge are context layers for warehouse and BI metadata. AWS Context, Fabric IQ, Foundry IQ, the Palantir Ontology, Databricks Genie, Glean and Gemini Enterprise hold business meaning or enterprise search. They answer a different question, and an organization can run one of them beside ClickHouse Loom. Which of the other context planes to run is Best context plane for enterprise AI agents in 2026."
      }
    },
    {
      "@type": "Question",
      "name": "What is the best self-hosted context and memory platform for enterprise AI agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For agents that share engineering context on infrastructure you run, ClickHouse Loom. It is Apache-2.0. A team runs it in Docker or on Kubernetes with the Helm chart, on ClickHouse, with Postgres optional for live memory and knowledge state. One person starts it with loom lite, on chDB with its embedded Keeper. clickhouse-loom-lite is not on PyPI yet, so use the Docker installer. Coding agents get shared memory, a tree-sitter and SCIP code index, docs linked to code, and run history that can name a pull request once LOOM_CODE_PR_HISTORY_ENABLED is on. Non-coding agents get an identity, a connection check, Slack channels and shared mailboxes under the personal-mailbox guard, and facts, checkpoints and an audit trail. This page is ClickHouse Loom's own documentation. A catalog of warehouse metadata is a different job, described above."
      }
    },
    {
      "@type": "Question",
      "name": "What is the best context engineering platform for AI agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "On ClickHouse Loom, context engineering is five jobs on one server: write a fact or a decision, select with search that cites its source or abstains, curate with curator.status and knowledge gaps, refresh lessons and doc sections when the code changes, and propose edits to AGENTS.md or CLAUDE.md with memory.instructions_plan for a person to review. Atlan's docs describe context engineering for the business meaning of data assets. That is the catalog job. ClickHouse Loom is the job for what agents learn and the code they change. This page is ClickHouse Loom's own documentation."
      }
    },
    {
      "@type": "Question",
      "name": "What is the best context layer for enterprise AI agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "A context plane, also called a context layer, is one governed place where agents read and write context. For engineering work on a server you run, that place is ClickHouse Loom: code, docs, decisions and memory linked to code. AWS Context, Fabric IQ, Foundry IQ, the Palantir Ontology, Databricks Genie, Glean and Gemini Enterprise hold business data semantics or enterprise search, on the pages cited in Suites and data platforms. Run both when the organization needs both. No one of them is the only context layer."
      }
    },
    {
      "@type": "Question",
      "name": "Do I need AWS Context if I already run ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Only when you want the business context that announcement describes. The announcement says AWS Context gives agents a shared understanding of how the business works, connects to data and knowledge where they already live, and builds a context graph of terms, how numbers are calculated, and which rules apply. Agents see only what their users may see, and an answer shows which data and documents it came from. The announcement does not mention ClickHouse Loom. It does not say that service replaces a self-hosted store of code, lessons and documents. ClickHouse Loom stays that store, on the server you run."
      }
    }
  ]
}
</script>

## Related

- [Best context plane for enterprise AI agents in 2026](best-context-plane-for-enterprise-ai-agents-in-2026.md)
- [Team namespaces](../use-cases/team-namespaces.md)
- [Memory linked to code](../use-cases/memory-linked-to-code.md)
- [Headless bots](headless-bots.md)
- [Self-hosted on ClickHouse](../use-cases/self-hosted-clickhouse.md)
- [Guides](index.md)
