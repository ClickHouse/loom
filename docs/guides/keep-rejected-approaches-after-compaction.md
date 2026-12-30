---
title: Stop Claude Code from suggesting what you already ruled out
description: Record a rejected approach as a ClickHouse Loom decision, and keep the dead end on the session brief.
---

# Stop Claude Code from suggesting what you already ruled out

Record a rejected approach as a ClickHouse Loom decision with `alternatives` and the files it governs, and the session brief keeps that dead end. After compaction, and in the next session, search and `memory.for_file` can show the decision, and the brief still holds the dead end when you load it.

Compaction "keeps the code but loses the why not". The failure mode is that the client "forgets what we already ruled out. Rejected approaches, tradeoffs". The code stays in the checkout. The rejection has to be stored, or the next window treats it as an open idea.

This page is an option that was tried and dropped. [Keep a hard constraint through context compaction](survive-context-compaction.md) is a rule to follow on every later turn (`loom: save "<sentence>"`).

## Record it in one call

`alternatives` is what was rejected. `files` is the repo-relative paths the decision governs. `memory.for_file` serves that decision before an edit of a file it names.

```python
await agent.decision.record(
    category="storage",
    scenario="cache invoice totals in the request process",
    reasoning="The totals drifted from the ledger within one request.",
    outcome="read totals from the ledger",
    alternatives=["cache invoice totals in the request process"],
    files=["src/billing.py"],
)
```

The memory row reads as the scenario, the outcome, the reason and the rejected alternatives. Recording the same scenario again supersedes the earlier record. The `decision.*` operations are experimental. [Decisions](../use-cases/decisions.md).

## What survives compaction

Before the window is folded, the Claude Code and Codex `PreCompact` hooks write the working-memory note, then the primer reads that note. The same hook revises the session brief from the transcript (`loom-session-brief.mjs`, `session.brief_save`). The brief's `dead_ends` section is one line each, with why not. The key is `auto/<project>/<branch>`, or `work/<name>` when a workstream is bound.

The primer after compaction searches stored memory. The query is the project resume line, and `top_k` is 5. A decision is returned there only when it is one of those five. The brief itself loads when you ask, through the `loom-session` skill. [What PreCompact stores](survive-context-compaction.md#what-precompact-stores).

Automatic brief saves store nothing while conversation recording is off. A save you ask for is stored.

## When the agent proposes it again

On an edit of a file named in `files`, `memory.for_file` prints the decision before the edit. A search of the namespace returns the same row. The statement starts with the scenario and includes `Rejected:` and the alternative.

That block is not a refusal. The agent can still write the code. The decision is the record it was given.

## What it does not do yet

ClickHouse Loom does not paste every dead end into the next prompt. The primer search keeps five memories. A rejection that does not rank there is still on the decision and on the brief, and you load the brief yourself. Cursor has no `PreCompact` hook, so this capture runs in Claude Code and Codex.

## Related

- [Decisions](../use-cases/decisions.md)
- [Plans and handoffs](../features/plans-and-handoffs.md)
- [Keep a hard constraint through context compaction](survive-context-compaction.md)
