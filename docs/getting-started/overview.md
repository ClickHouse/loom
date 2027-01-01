---
description: ClickHouse Loom stores memory, documents and a code index for coding agents. This page says when that server is the right one to run.
seo:
  title: "ClickHouse Loom: when it fits"
---

# Overview

ClickHouse Loom is a server that stores memory, documents, conversations, an entity graph and a
code index for coding agents, as rows in ClickHouse, with
[Postgres](../operations/postgres.md) as an option for live memory and knowledge state.
Agents and people reach it over MCP, HTTP, the Python, TypeScript and Rust SDKs,
and the dashboard. It is Apache-2.0. This page helps you decide whether it fits.

## What it does

- **Memory that lasts.** Facts an agent saves are there in later sessions and in other
  tools, one claim per key, with history, provenance and validity. It can be one person's
  memory or shared by many agents and people.
- **Write-time checks.** A near-duplicate merges, a contradiction is flagged, a write
  against a pinned fact is refused.
- **Search that abstains.** `memory.search` returns `abstain=true` with a reason code
  when nothing clears a gate calibrated for your embedder.
- **Audit and erasure.** Every write that changes memory leaves a content-hashed audit
  row. `erasure.request` ends with a residue census over every table the read paths
  touch.
- **A code index with its history.** Search, symbols, callers, impact, PR history with
  review comments and bisect candidates for your repositories, each answer naming the
  commit and index tier behind it. With a tracker source connected, the issue tracker
  too: duplicate checks, issue↔PR links and flaky tests.

Memory and the code index are separate planes on one server. Use either alone or both.
Memory needs a server and a writer token. The code index also needs a repository added
(`LOOM_CODE_REPOS_JSON`, or **Repositories → Add repository** in the dashboard where the
[repository-job sandbox](../operations/code-index-operations.md#repository-job-sandbox) runs);
the `code_ingest` worker, on by default, then follows every push. The
[Claude Code and Codex plugins](connect-a-coding-agent.md) use both.

## Where namespaces fit

- An **org** is the tenant.
- A **namespace** is the unit of sharing and access inside it. A deployment usually has
  one per team or project, one per bot that must stay isolated, one `personal-<slug>`
  per person (created on first use, and the default for that person's MCP clients), and one `code-<repo>[-<branch>]` per indexed branch.
- Every member of a namespace reads every row in it.
- `agent` records who wrote a row; it is not a boundary.
- `user_id` / `read_scope=own_user` separates end users inside one bot's namespace.
- Access is a role (viewer/writer/admin) on a namespace, carried by a token or added by a
  grant.

[Identities and namespaces](../concepts/identities-and-namespaces.md) has the full model.

## When Loom fits

- You use several AI tools and want them to share what you told any of them, in a
  personal namespace.
- Several tools and people (Claude Code, Codex, Cursor, a support bot, a person at the
  dashboard) need the same memory.
- You want SQL over what your agents know: facts, traces, costs and audit rows are
  ClickHouse tables.
- You already run ClickHouse, or can. It is Loom's one required store;
  [Postgres](../operations/postgres.md) is an option for live memory and knowledge
  state.
- An abstain or a flagged conflict is better than a confident wrong answer.
- You need history, provenance, audit or verifiable erasure.
- Coding agents need an index of your repositories.

## When it does not fit

| Situation                                                    | Why not                                                     | Consider instead                                |
| ------------------------------------------------------------ | ----------------------------------------------------------- | ----------------------------------------------- |
| One agent, one process, short-lived memory                   | A server and a database are overhead when nothing is shared | An in-process memory library                    |
| Sub-millisecond key lookups on a hot path                    | Every read is a database query                              | A cache in front of your own store              |
| Whole-graph analytics or long paths                          | Traversal is one bounded query per hop, at most four hops   | A graph store, fed by `loom entity-export`      |
| You need an agent framework                                  | Loom does not run the agent loop, prompts or model          | An agent framework, with Loom as its memory     |
| A compliance guarantee out of the box                        | Erasure and audit are engineering primitives                | Your compliance process, using those primitives |
| Production on single-node ClickHouse OSS with no backup plan | No replication or point-in-time recovery                    | ClickHouse Cloud                                |
| Frozen APIs                                                  | Operations and fields change between releases               | Pin a release; check `ops.capabilities`         |

Memory keeps two clocks: when a fact held (`valid_at`, `valid_to`) and when Loom
recorded each version. A read can ask about either or both, and its coverage statement
says what could be reconstructed
([past-time reads](../features/memory/past-time-reads.md)). Some parts need an operator to turn them
on: the code index, tracker sources, OAuth, telemetry export, and erasure in Langfuse,
ClickStack.

## Why not just inline comments or regression tests?

A comment next to a function is what a person sees when they read that file. A regression
test fails when the behavior it checks changes. Keep both. A memory is a separate claim,
with a writer and a history, linked to the files or definitions it names. Use it for a
claim that should reach an agent editing another file, that a team searches without
pasting it into the source, or that should say when the code it names has moved, changed
or gone.

### How a linked memory reaches the agent

`memory.for_file` returns memories whose `files` name the path, and memories the
`memory_code_links` worker linked to code in that file. A line whose code is not `fresh`
says so.
[Tags, entities and files](../concepts/memory.md#tags-entities-and-files) ·
[Memories linked to code](../concepts/memory.md#memories-linked-to-code).

A code read such as `code.symbol`, `code.search` or `code.callers` attaches linked
memories as `lessons`, each with `code_state`, when `include_lessons` stays at its
default, `true`.

The Claude Code and Codex session-start hook injects `context.pack`. A new or cleared
session, with prompt recall left at its default `first`, sends no query: the pack lists
pinned and newest memories. A resumed or compacted session keeps the search. A memory in
that primer can carry `code_state`. The file's own block is the file-context hook below.

| Client                                      | What puts a linked memory in front of the agent                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Claude Code                                 | The plugin's file-context hook calls `memory.for_file` and adds the block to the model: after a local read of a checkout file (`Read`, a one-file `Grep`, or a shell read or one-file grep the hook can follow), and before `Edit`, `Write`, `MultiEdit` or `NotebookEdit`. The agent makes no tool call for that block. A file is asked once per session and agent context, until a compaction, which forgets the files already shown. A later read asks again while the session is still under 40 answered lookups. That count stays across the compaction. Before an edit, a file last shown more than `LOOM_FILE_CONTEXT_TTL_MIN` minutes ago (30 by default) is asked again. Reads ask at most three files a call and 40 a session. `LOOM_FILE_CONTEXT=off` turns the block off. A server the hook cannot reach adds nothing, and the edit proceeds. The code shunt and a prompt's code pointers call the index with `include_lessons` false, so those answers carry no lessons. Lessons on a code answer arrive when the agent calls a code tool and leaves `include_lessons` on. [File context](../features/integrations/claude-code.md#what-the-hooks-do) |
| Codex                                       | The same scripts and the same limits, including index answers sent with `include_lessons` false. Before an edit the hook matches `apply_patch`, `Edit`, `Write` and `MultiEdit` (up to three paths in one `apply_patch`). After a read it matches a shell tool (`Bash`, `shell`, `exec_command`, `local_shell`). Codex runs a plugin hook after you approve it. [Approve the hooks](../features/integrations/codex.md#approve-the-hooks)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| Cline CLI (experimental)                    | Project hooks run the same file-context script on a file read or an edit. Cline shows that PreToolUse context on the model's next request, so the read before the edit is what brings the block in time. The block from the edit itself is visible after that edit. [Cline hooks](../../integrations/cline/README.md)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| Cursor                                      | The Cursor plugin lists MCP tools and skills. It has no hook that adds this block. On the `coding` toolset the agent calls `loom_op` with `op` set to `memory.for_file`; that op is not its own listed tool. A listed code tool such as `loom_code_symbol` returns `lessons` with `include_lessons` left on. `loom install --client cursor` can add a code hook. A `Read` is recorded and is neither answered from the index nor refused. A `Shell` command that names a directory, and a one-file `Grep` for a symbol, can be refused with the index text. Those lookups send `include_lessons` false, so the refusal carries no lessons. The optional `sessionEnd` hook stores a transcript and adds no memory to the model. [Cursor](../features/integrations/cursor.md)                                                                                                                                                                                                                                                                                                                                                                                       |
| Gemini CLI, GitHub Copilot CLI and OpenCode | The same MCP calls as Cursor: `loom_op` for `memory.for_file`, and a listed code tool for `lessons`. `loom install` can add the code hook. A lookup it refuses sends `include_lessons` false, so the refusal carries no lessons. Which calls it refuses for each client is in the [client table](../features/code-index/agent-use.md#clients-with-a-code-hook). The Gemini CLI extension ships skills and no memory hooks. GitHub Copilot in VS Code is the MCP entry alone. [Integrations](../features/integrations/index.md) · [Code hook](../guides/code-hook-in-other-clients.md)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| Any other MCP client                        | Nothing is added for the agent. The [agent instructions](../features/integrations/agent-instructions.md) tell it to call `loom_context_pack` at the start of a task and `loom_op` with `op` set to `memory.for_file` before an edit, unless a hook already put that context in the session.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |

### Beside a comment or a test

| Already in the repository                                                                                    | What Loom adds beside it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| A comment explains the function to a person reading that file.                                               | `files` lists every path the claim is about. `memory.for_file` serves it when any of those files is edited, and a code link serves it with the definition it names, including a definition in another file.                                                                                                                                                                                                                                                                                                                                |
| A regression test fails the build when the behavior changes.                                                 | `decision.record` stores the choice, the reason and the rejected options. `decision.outcome` appends what happened later. `experiment.record` stores what was tried and the result. `actor` and `memory.history` keep who wrote the row and the earlier text. `memory.evidence` returns the turns an extracted fact came from. The `decision.*` and `experiment.*` operations are experimental. [Decisions](../use-cases/decisions.md) · [Development knowledge](../use-cases/development-knowledge.md) · [Status](../reference/status.md) |
| A comment keeps the spelling in the file until someone edits the comment.                                    | A link follows a rename or a move. A read names the new place: `moved` when only the place changed, `changed` when the text changed too. In the repository's code namespace, a link pass can replace a certain old name in the lesson text. [A memory's text after a rename](../concepts/memory.md#a-memorys-text-after-a-rename)                                                                                                                                                                                                          |
| A comment inside a deleted function goes away with that function. A note in another file stays until edited. | When the linked code is gone, the link reads `missing`. With `retire_removed` (the default), search leaves out a memory whose links are all `missing`, unless a person pinned, locked or verified it. `namespace.validate` lists it under `code_links_stale`. [Memory linked to code](../use-cases/memory-linked-to-code.md)                                                                                                                                                                                                               |
| The checkout holds the files every clone contains.                                                           | The claim lives in the namespace. Every member who can read that namespace can search it, and the source stays free of the incident write-up. [Identities and namespaces](../concepts/identities-and-namespaces.md)                                                                                                                                                                                                                                                                                                                        |

An edit that is still only in a checkout leaves `code_state` where it was. A memory
with no `repo:` tag, and not written in a code namespace, is not linked. A qualified
name the indexed trunk does not define yet stays unlinked until trunk defines that name
as one target, and the worker drops one older than `memory_code_links_pending_days` (14
by default). The index can trail the branch.

## What each property costs

| Property                          | Mechanism                                                                                               | Cost                                                                                                                          |
| --------------------------------- | ------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| One engine (ClickHouse authority) | Vector, lexical, graph, filters, audit and erasure are SQL over the same rows                           | Every read is a query. Readers pay `FINAL` on versioned rows. Derived rows (entities, summaries) land later, through workers. |
| Abstain instead of a weak match   | Gates derived at boot from the embedder's own cosine distribution (`LOOM_ADAPTIVE_THRESHOLDS`)          | Some weak but correct matches are refused; set `min_similarity` or `floor_mode` per request.                                  |
| Facts that change                 | Merge, duplicate, conflict and pinned verdicts on each write; append-only `loom.memory_versions`        | Each write compares against neighbours. A paraphrase can wait in the review queue until someone resolves it.                  |
| Explainable ranking               | `memory.search` with `explain=true` itemises each hit's score; hits carry `source_class` and `verified` | `explain` is off by default; `explain=true` makes each hit larger.                                                            |
| Sharing with access control       | The identity tuple on every row; tokens and grants carry namespace roles                                | You mint and rotate tokens and grant roles. A cross-principal leakage suite gates every read op in CI.                        |
| Erasure you can check             | A resumable saga ending in a residue census; external backends fail closed                              | An erasure is a multi-step job. A backend that cannot confirm deletion leaves the saga `failed` for manual escalation.        |
| Code answers with freshness       | Parser and compiler (SCIP) tiers; answers carry `as_of.commit` and a stale flag                         | A large repository takes hours to index. The compiler tier needs the toolchain.                                               |

Quality claims are yours to measure. The repository ships the benchmark harnesses and
the raw results behind the published numbers ([results](../benchmarks/results.md)). Run the gates
on your deployment with real providers before relying on a default
([running](../benchmarks/running.md)).

## Decision checklist

Two or more answers in the right-hand column mean Loom is probably the wrong tool.

| Question                                                                  | Points to Loom | Points away             |
| ------------------------------------------------------------------------- | -------------- | ----------------------- |
| Do two or more tools or agents need to share memory?                      | Yes            | No, one process         |
| Can you run ClickHouse and operate a service?                             | Yes            | No, you want it managed |
| Must the data stay in your own infrastructure?                            | Yes            | No preference           |
| Is an abstain or a flagged conflict better than a confident wrong answer? | Yes            | Always return something |
| Do you need history, provenance, audit or verifiable erasure?             | Yes            | No                      |
| Is your hot path a key lookup under a millisecond?                        | No             | Yes                     |
| Do you need whole-graph analytics rather than a few hops?                 | No             | Yes                     |
| Can you absorb API changes between releases, or pin one?                  | Yes            | No                      |
| Will you pay for a real embedder and LLM, and bench on your data?         | Yes            | No                      |

## Prerequisites

| You need                                          | For                                                                                                                                                                                                                                                            |
| ------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ClickHouse (OSS to evaluate, Cloud in production) | Everything. See [ClickHouse requirements](../operations/deployment.md#clickhouse-requirements).                                                                                                                                                                |
| Postgres 16+ (optional)                           | Live memory and knowledge state under the [Postgres memory authority](../operations/postgres.md), chosen at a deployment's first boot; needs a synchronous standby unless `LOOM_PG_DURABILITY=local` ([requirements](../operations/postgres.md#requirements)). |
| Docker with Compose 2.20 or later                 | The released local stack (one-line installer; on Windows, [from WSL 2](./quickstart.md#fast-path-released-image-no-clone)) and server image.                                                                                                                   |
| Python 3.12+                                      | Contributor-only `loom up`, server development and operator CLI work.                                                                                                                                                                                          |
| An embedding provider                             | Real retrieval: OpenAI, Gemini, or the local CPU embedder the released stack uses.                                                                                                                                                                             |
| An LLM provider                                   | Extraction, `memory.ask` synthesis, `code.ask`: OpenAI or Anthropic.                                                                                                                                                                                           |
| Tokens and namespaces                             | Access. See [tokens and grants](../guides/tokens-and-grants.md).                                                                                                                                                                                               |
| For the code index                                | Git access to the repositories, `LOOM_CODE_GITHUB_TOKEN` for PR history, and time for the first index.                                                                                                                                                         |

## Next

[Evaluate Loom](evaluate.md) separates a product smoke test from a real quality
evaluation. [Quickstart](quickstart.md) runs the local stack.
[Deployment](../operations/deployment.md) runs it for a team. The
[documentation home](../index.md) links to guides, features, and reference pages.
