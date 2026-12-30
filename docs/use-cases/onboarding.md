---
title: "How do new engineers and their coding agents pick up the team's tribal knowledge?"
description: "Point a new engineer and their coding agent at saved decisions, the code index, lessons on a file, and the session brief for a line of work."
seo:
  title: "How do new engineers and their coding agents pick up the team's tribal knowledge?"
---

# How do new engineers and their coding agents pick up the team's tribal knowledge?

## Short answer

"Tribal knowledge in software engineering has no real solution" is what happens when the reason for a change lives only in a conversation. ClickHouse Loom is the store a new engineer and their coding agent both read: decisions, lessons linked to code, and documents, on a server the team runs. "Our codebase accidentally became the company brain" is the other failure, and the code index is how an agent reads that repository without treating the checkout as the only copy of the decision.

## Connect with the AGENTS.md block

Paste the block from [agent instructions](../features/integrations/agent-instructions.md) into `AGENTS.md` or `CLAUDE.md`. It tells a coding agent when to call ClickHouse Loom for memory linked to code, the code index, documents, decisions and run history. A client with no hooks does not load that context on its own. The block tells the agent to make two calls unless a hook already put the context in the session: `context.pack` at the start of a task, and `memory.for_file` before an edit.

The Claude Code and Codex plugins load memory through their hooks, including a file's lessons before an edit. Where those hooks already put the context in the session, the block says the two calls are not made again.

## Decisions, and why

A decision worth keeping is a record: the scenario, what was chosen, why, and what was rejected. `decision.record` writes that record and a memory row under the same key. `decision.outcome` appends what happened later. The `decision.*` operations are experimental. [Recording engineering decisions](decisions.md).

`files` on the record puts it on `memory.for_file` before an edit of a file it names. There is no published accuracy number for decision lookup.

## The code map: callers and impact

`code.symbol`, `code.callers`, `code.impact` and `code.search` answer from the repositories you add. Nothing is read from an agent's checkout. A lesson returned with a definition says whether that code moved, changed, or is gone. [Code index](code-intelligence.md).

The repository has to be added, and the index can trail the branch. `code.index_status` reports each tier's indexed commit. A definition the index has not reached yet is absent, not a proof that the symbol does not exist.

## Lessons shown before an edit

The Claude Code and Codex plugins show a file's lessons before an edit. The file-context hook calls `memory.for_file` and adds that block before the edit runs. [What the hooks do](../features/integrations/claude-code.md#what-the-hooks-do). The same lessons are on `code.symbol` and the other code reads, for any client that calls them.

The Cursor plugin has no hooks, so it does not show that block. Any agent, Cursor included, reads the lessons from the code tools. `loom install --client cursor` can register a separate code hook and a `sessionEnd` hook. The code hook answers whole-file reads and one-file symbol searches from the index. It is not the pre-edit lesson block. [Cursor](../features/integrations/cursor.md).

A lesson linked to indexed code comes back with a warning when that code changes. The warning is the link state. It is not a rewrite of the lesson text. [Memory linked to code](memory-linked-to-code.md).

## Session briefs

A session brief is the resumable state of one line of work: goal, status, decisions, dead ends, what is done, what is open. `session.brief_save` revises it. `session.brief_get` loads one by key, or the newest a session wrote, or the newest for a project. The Claude Code and Codex plugins save a brief at compaction and at session end. They do not load one on their own. Loading happens when the person asks, through the `loom-session` skill or the briefs section of the dashboard, unless `LOOM_SESSION_BRIEF_PRIMER` is `on`. [Session briefs](../features/conversations-and-sessions.md#session-briefs).

A brief is not a substitute for a decision. It is the state of one line of work. A decision other sessions should find is still `decision.record` or `memory.set`.

What was never written down is not in the namespace. The code index reads the repository you added. It does not recover a conversation that was never saved.

## When another tool fits better

Rules that belong in every checkout stay in the repository: `AGENTS.md`, a linter, a review rule in CI. ClickHouse Loom is for what a later session has to search, and for a lesson that should say when the code it names has changed.

A wiki only people read, with no agent and no link to a definition, is a document system. Put a page there when the audience is people browsing. Put a short claim in ClickHouse Loom when an agent should find it from a file or a question, and point the claim at the page.
