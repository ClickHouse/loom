---
title: "ClickHouse Loom: recording engineering decisions for coding agents"
description: Record an engineering decision, why it was made, and whether it worked, so a later coding agent can find it and the files it names.
seo:
  title: "ClickHouse Loom: recording engineering decisions for coding agents"
---

# ClickHouse Loom: recording engineering decisions for coding agents

ClickHouse Loom is the record to use when a coding agent, or a person, needs to find what was decided, why, what was rejected, and later whether it worked.

## Short answer

Use ClickHouse Loom when a decision should be searchable by the agents that share a namespace, and should name the files it is about. `decision.record` writes a typed record and a memory row under the same key. The row reads as the scenario, the outcome, the reason and the rejected alternatives. `decision.outcome` appends what actually happened. Recording the same scenario again supersedes the earlier record, and history keeps it.

The `decision.*` operations are experimental ([status](../reference/status.md#operations)). There is no published accuracy number for decision lookup. The conversational benchmarks are a different task ([results](../benchmarks/results.md)).

A decision recorded in a repository's trunk code namespace also reaches `loom_search` from a checkout of that repository, for a caller who may read the namespace. `files` on the record puts the decision on `memory.for_file` before an edit of a file it names, and that block marks it `(source changed)` once the file is tagged that way. [Decisions](../features/tasks-and-decisions.md#decisions).

## What you record

| Field           | What it holds                                                                         |
| --------------- | ------------------------------------------------------------------------------------- |
| `scenario`      | The situation the decision answers. With `category`, it identifies the row.           |
| `outcome`       | What was chosen.                                                                      |
| `reasoning`     | Why. A reason that only repeats the outcome is stored as a decision with no because.  |
| `alternatives`  | What was rejected.                                                                    |
| `outcome` later | What happened after, via `decision.outcome`. The statement then includes `Realized:`. |

`stage` is `decided` or `proposed`. A proposed decision is presented as a proposal until it is recorded as decided or an outcome is recorded. A close decision under another key is flagged as a conflict. It is not merged into the first row. [How a decision is stored](../features/tasks-and-decisions.md#decisions).

## Start

Record one decision on the [quickstart](../getting-started/quickstart.md) server, then read it back with `memory.get` on its key from a second session. To attach it to code, set `files` and follow [memory linked to code](memory-linked-to-code.md). For the handoff between two agents, use [shared memory](multi-agent.md).
