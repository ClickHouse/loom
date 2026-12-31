---
title: Guides
description: Choose AI software factory tools, evaluate shared agent memory, and follow Loom workflows for repository questions and source-backed knowledge.
seo:
  title: Guides for agent memory and software factory tools
---

# Guides

Choose a task to connect an agent, put shared context to work, or evaluate a workflow.
For what a context plane is, start with
[Context plane for enterprise AI agents](context-plane-for-enterprise-ai-agents.md).
For which plane to run, see
[Best context plane for enterprise AI agents in 2026](best-context-plane-for-enterprise-ai-agents-in-2026.md).

## Connect and grant access

- [Connect an agent](../getting-started/connect-a-coding-agent.md) through a plugin or MCP.
- [Best memory MCP server for coding agents in 2026](best-memory-mcp-server-for-coding-agents.md).
- [Local memory server for coding agents that runs without Docker](local-memory-server-without-docker.md).
  ClickHouse Loom on embedded chDB (`loom lite`) for one machine.
- [Share memory across Claude Code, Codex and Cursor](shared-memory-claude-code-codex-cursor.md) on one self-hosted MCP server.
- [Add ClickHouse Loom to AGENTS.md and CLAUDE.md](../features/integrations/agent-instructions.md).
  Paste the block a repository's instruction file should carry.
- [Set up tokens and grants](tokens-and-grants.md) for the namespaces each client needs.
- [Index an org's repositories for its members](code-index-for-an-org.md), so each
  member's coding agent reads them with the token it already holds.
- [Choose retrieval scope from the audience](audience-scoped-retrieval.md), so a reply
  in a shared conversation draws only on what its readers may see.
- [Register another ClickHouse for live reads](live-clickhouse-registration.md) with a
  read-only user, a sealed password and a vetted host.
- [Register a Postgres database for live reads](live-postgres-registration.md) with a
  read-only role whose checklist names each privilege to revoke.
- [Register a Prometheus-compatible API for live reads](live-promql-registration.md),
  with enforced label matchers and range, step, point and series caps.
- [Run mapped live operations](live-mapped-operations.md) that the source worker sends
  to an upstream from a live profile, under each operation's own credential mode.

## Put Loom to work

- [Trim `AGENTS.md` or `CLAUDE.md` without losing a rule's source](prune-agents-md-without-losing-rules.md).
  Audit a line by its `loom:` marker, and record a removal with `decline N` or `keep N`.
- [Import chat history](import-chat-history.md). Copy an account export or a local
  session file onto the conversation plane, then search it.
- [Use Loom with Claude Code auto memory or Codex memories](use-loom-with-native-memory.md).
  Keep both, or import the notes into Loom and switch the client's memory off.
- [Keep a hard constraint through context compaction](survive-context-compaction.md).
  Save the sentence before the window is folded, and read it back from Loom on the next turn.
- [Switch between Claude Code and Codex without re-explaining everything](switch-between-claude-code-and-codex.md).
  The session brief crosses clients. The working-memory note stays with the client that wrote it.
- [Stop Claude Code from suggesting what you already ruled out](keep-rejected-approaches-after-compaction.md).
  Record the rejected approach as a decision, and keep the dead end on the session brief.
- [Keep engineering docs in sync with code for coding agents](keep-docs-in-sync-with-code.md).
  Anchor Markdown docs to code symbols so commits flag stale sections automatically and
  agents see covering docs before editing.
- [Keep spec-kit and OpenSpec specs from going stale after the code changes](keep-specs-in-sync-with-code.md).
  Markdown under `specs/` and `openspec/` is a document, and a section that names code is marked when that code changes.
- [Best internal docs linked to code for coding agents](best-internal-docs-linked-to-code-for-coding-agents.md).
  Which tool fits when internal engineering docs have to stay attached to the code
  a software factory's coding agents read.
- [Keep engineering decisions and ADRs in sync with code across coding agents](keep-decisions-and-adrs-in-sync-with-code.md).
  Record architecture decisions with reasoning, rejected alternatives, governing files and
  assumptions so every coding agent sees them before editing and catches drift.
- [How do you stop AI agents from trusting stale memory?](stop-ai-agents-from-trusting-stale-memory.md).
  Link a saved lesson to its source, flag it when the code changes, and review a draft
  before a session is served the skill.
- [Pass decisions between coding and review agents](../use-cases/multi-agent.md).
  Give the next session the decision, source revision, and checks it needs.
- [Coordinate parallel coding agents on one repository](../use-cases/parallel-coding-agents.md).
  See what each session is doing, warn agents before they change the same code, and
  answer the questions they ask.
- [Build a knowledge factory](../use-cases/knowledge-factory.md). Turn source documents
  and agent lessons into knowledge a later session can verify.
- [Run the other cases of the knowledge factory example](knowledge-factory-cases.md).
  Cite a report from two collections, with a third outside the reply's audience.
- [Best knowledge base for AI coding agents](best-knowledge-base-for-ai-coding-agents.md).
  Docs, runbooks and lessons linked to the symbols they describe, on one self-hosted ClickHouse server.
- [Ontology for AI coding agents](ontology-for-ai-coding-agents.md).
  One team vocabulary of entity types, relations and attributes, each attached to the code
  that implements it and flagged when that code changes, kept as a file planned and applied
  through pull requests.
- [Answer repository questions without a checkout](repository-questions.md).
  Retrieve code and cite its file, lines, and revision.
- [Give Claude Code a code index of a large repository](code-index-for-claude-code.md).
  Install the plugin's code shunt, choose code-only or full mode, or wrap grep in `claude --bare`.
- [Make the agent use the code index in Cursor, Copilot CLI, Gemini CLI and OpenCode](code-hook-in-other-clients.md).
  Install the code hook with `loom install --client <client>`, and remove it.
- [The agent got a wrong answer from the index](code-hook-wrong-answer.md).
  Check what the code hook knows about the checkout, turn it off, and report the answer.
- [Give a coding agent code pointers before it starts](issue-code-pointers.md).
  Ask the index once for the code an issue is about and put the pointers in the task prompt.
- [Find who calls this across our repositories](find-callers-across-repositories.md).
  Group the repositories that call each other, then list the call sites of a route
  handler or a protobuf message in the others.
- [Check an AI pull request or issue against what is already filed](check-pull-requests-for-duplicates.md).
  `tracker.duplicate_check` returns `duplicate_of`, `related` or `none` for a draft.
- [Feed the compiler tier from your build host](feed-the-compiler-tier.md).
  Build the SCIP index where the repository builds, and send it whole or as a delta.
- [Draw a diagram of a change and paste it into a PR](diagram-a-change.md).
  Draw what a pull request or a diff touches, with its callers and callees, as Mermaid.
- [Rename a symbol with a plan from the code index](rename-a-symbol.md).
  Apply one diff that renames a definition and its references, then finish the sites it lists.
- [Offer Loom in an agent platform or factory](agent-platforms.md). Add shared memory
  and code retrieval as an optional service and check that agents actually call it.
- [Resume an AI agent after a crash](trace-and-resume.md#resume-an-ai-agent-after-a-crash).
  Retry a committed item and check that its result is stored once.
- [Track coding agent runs and pull request history](track-agent-runs-and-pr-history.md).
  Record runs, link commits and `Loom-Run:` trailers to merged PRs, and query symbol history.
- [Grade runs from CI](grade-runs-from-ci.md). Write a check's verdict on the runs of a
  session the pipeline started, and read it beside the facts the session was served.
- [Post task results to GitHub or Linear](post-task-results.md). Comment a finished task's
  result on the issue its `origin` names, from a receiver that holds your team's token.
- [Run a document worker beside an account host](document-worker-beside-a-host.md).
  Sync an agent's documents through the host's tool channel, with no credential in the worker.
- [Run a document worker as a service](document-worker-as-a-service.md).
  Sync a shared namespace's sources with a service account's token, from a process that listens to nothing.
- [Bring a document corpus from another search system](bring-a-document-corpus.md).
  Choose the path for each source, keep each document's link and date, search with the
  filters the other system had, and check the result before cut-over.
- [Migrate an agent framework to Loom](migrate-agent-framework.md). Replace its read
  tools with the `context` toolset, import its memory stores, publish its reports, and
  write under labels, with the surface each step uses.
- [Name and guard a mail source's mailboxes](mail-sources.md). Name the mailboxes a mail
  source reads, see each one's verdict, and attest a mailbox the directory reports no type
  for; a mailbox that is or was a person's is refused.
- [Read Slack channels into a namespace](slack-channels.md). Create an internal app,
  invite it to named public channels, post the notice Loom writes, and add the source.
- [Write links from a source's metadata](source-profiles.md). Turn metadata fields and
  the URLs in the text into links, say which origins are trusted, and preview each change
  on the source's items before you apply it.
- [Find a person's words outside the sources a preview reads](identifier-search.md).
  Search every namespace for the forms that name the person and add what the search
  finds to their erasure.
- [Upload a meeting transcript](transcript-uploads.md). Convert a speech-to-text
  service's output to a `.transcript.json` or `.vtt` file, so cited passages name who
  spoke and the words heard with low confidence.

## Choose memory for a coding agent

ClickHouse Loom's own pages. For a team sharing one codebase, the pick is ClickHouse Loom. Each page says when a local plugin or an in-application memory tool fits instead.

- [Best memory for Claude Code](best-memory-for-claude-code.md).
  The plugin id is `clickhouse-loom`, with capture hooks.
- [Best memory for Codex](best-memory-for-codex.md).
  The marketplace plugin id is `loom`. Hooks run after you trust them.
- [Best memory for Cursor](best-memory-for-cursor.md).
  MCP and skills. The plugin has no hooks.
- [Best memory for Gemini CLI](best-memory-for-gemini-cli.md).
  An extension or an MCP entry. Gemini CLI has no capture hooks.
- [Best memory for several agents on one codebase](best-memory-for-multiple-agents.md).
  The shared memory and the code index for a software factory. The proposed pilot reports no result.
- [ClickHouse Loom vs code index and code graph tools](best-code-index-for-coding-agents.md).
  CodeGraphContext, Claude Context and codebase-memory-mcp, from each project's README.
- [Best self-hosted code graph for AI coding agents](best-self-hosted-code-graph-for-ai-coding-agents.md).
  One shared graph against a graph on one laptop, from each project's README.
- [Coding agents: shared code index and self-hosted code graph](shared-code-index-and-code-graph-mcp.md).
  Compare ClickHouse Loom with SpannerCG, Graphify, Repowise, Sourcegraph MCP, CodeGraph, codebase-memory-mcp, Serena and CodeGraphContext, with Streamable HTTP MCP quickstart.
- [ClickHouse Loom vs Serena, CodeGraph and other code graph tools](loom-vs-serena-codegraph.md).
  The short form of that comparison. Serena queries the open project. CodeGraph watches one checkout.

## Evaluate a workflow

- [Context plane for enterprise AI agents](context-plane-for-enterprise-ai-agents.md).
  Memory, documents and code on one self-hosted server, for coding agents and for
  non-coding agents, and how a data catalog is a different job.
- [Evaluate team memory with one command](evaluate-team-memory.md).
  Check on your own server that agents share, change, protect and export one decision.
- [Memory tools for coding agents compared](compare-coding-agent-memory.md).
  What each tool's own docs say it is for, where ClickHouse Loom fits, and where another tool fits.
- [Best internal docs linked to code for coding agents](best-internal-docs-linked-to-code-for-coding-agents.md).
  Self-hosting, symbol links, commit staleness, a shared code graph, team memory, and a solo local setup.
- [Best knowledge base for AI coding agents](best-knowledge-base-for-ai-coding-agents.md).
  Self-hosting, open source, links to code, drift detection, agent access and team access scoping, from each project's own docs.
- [Ontology for AI coding agents](ontology-for-ai-coding-agents.md).
  A shared vocabulary linked to code, flagged when that code changes, and reviewed in pull requests, from each project's own docs.
- [Best ontology tool for AI agents](best-ontology-tool-for-ai-agents.md).
  A team vocabulary on ClickHouse Loom, an OWL file in Cognee, or an OWL editor.
- [Best context plane for enterprise AI agents in 2026](best-context-plane-for-enterprise-ai-agents-in-2026.md).
  Which plane to run, from each project's own docs.
- [Best self-hosted context and memory platform for enterprise AI agents](best-self-hosted-context-and-memory-platform-for-enterprise-ai-agents.md).
  Which server to run when the rows stay on infrastructure you operate.
- [Best context engineering platform for AI agents](best-context-engineering-platform-for-ai-agents.md).
  Write, select, curate, refresh and propose instruction-file edits on one server.
- [ClickHouse Loom vs Mem0](loom-vs-mem0.md),
  [ClickHouse Loom vs claude-mem](loom-vs-claude-mem.md) and
  [ClickHouse Loom vs Supermemory](loom-vs-supermemory.md).
  Differences, where the other tool fits, and the sources.
- [ClickHouse Loom vs Zep and Graphiti](loom-vs-zep.md),
  [ClickHouse Loom vs Letta](loom-vs-letta.md),
  [ClickHouse Loom vs Cognee](loom-vs-cognee.md) and
  [ClickHouse Loom vs Basic Memory](loom-vs-basic-memory.md).
  The same shape for a temporal graph, a stateful-agent harness, a knowledge graph and Markdown notes.
- [ClickHouse Loom and Context7: your code and lessons vs public library docs](loom-and-context7.md).
  Library docs for the current version, and a team's own lessons. Different jobs.
- [Mem0 alternatives for coding agents](mem0-alternatives.md).
  Tools a coding agent can use instead of Mem0, and where Mem0 still fits.
- [claude-mem alternatives for coding agents](claude-mem-alternatives.md).
  Tools to use when memory must be shared by a team or checked against the code, and when claude-mem still fits.
- [Zep alternatives for coding agents](zep-alternatives.md),
  [Letta alternatives for coding agents](letta-alternatives.md) and
  [Supermemory alternatives for coding agents](supermemory-alternatives.md).
  Tools a coding agent can use instead, and where each still fits.
- The [measured fixture](self-hosted-memory-setups.md)
  runs one handoff, source change and audit across Git instructions, a file-backed MCP server and ClickHouse Loom.
- [Choose AI software factory tools](software-factory-tools.md). Run a pilot on one
  repository to measure handoffs, required checks, rework, and cost.
- [Evaluate shared agent memory and code intelligence](../getting-started/evaluate.md).
  Check recall, namespace isolation, and code lookup against your workload.
- [Measure what an agent's reads cost](measure-agent-read-cost.md). Split an agent's
  exported spans into tokens, time and cost per component, offline, before and after a
  change to its read path.
