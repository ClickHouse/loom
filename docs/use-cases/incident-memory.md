---
title: "How do I make an on-call agent remember past incidents and runbooks?"
description: "Save each incident finding under a stable key, hand the case from investigator to confirmer, and keep runbooks and procedures a later page can search."
seo:
  title: "How do I make an on-call agent remember past incidents and runbooks?"
---

# How do I make an on-call agent remember past incidents and runbooks?

## Short answer

An on-call agent that "remembers the last time you got paged" needs each finding under a stable key, in a namespace a writer and a reader both hold. ClickHouse Loom does that handoff with no code index. Search on the component and the symptom is what "surfaces the closest past incidents when an alert fires". One JSON blob per checkpoint, written with `memory.set`, is the shape that breaks that search.

## Save a finding, then hand it off

Give the person who confirms a resolution a token that can read and save, and the investigator a reader token, on the same namespace and the same server. Each token is its own. Share the case key and the writer's agent name. [Store an investigation agent's memory](../guides/investigation-agent-memory.md).

Save with `memory.set` under a key a person can read, such as `cases/<id>`, `memory_type` `semantic`, and a short `lead` in the value. `semantic` is what other tickets can match. An episodic row can be read by its key and stays out of memory search. Put the component, the version, the evidence and the open hypothesis in their own fields. Keep the lead short. Store a long report with `knowledge.upsert`, and point a one-paragraph memory row at the same key.

The reader looks up a known case with `memory.get` on that key, or searches with `loom_search` on the component and the symptom. A tag shared across incidents includes other tickets. A tag that is only this case id excludes them. Compare the lead with the evidence in front of you before you reuse a check. Mutable state still has to be checked.

A checkpoint the agent resumes from (partial results, step outputs) is a context blob: `context.offload` with a `summary` and a `ttl_seconds`, then `context.fetch`. A small cursor of ids already done fits a working-memory block. Neither of those is a memory row. [Which plane holds what](../guides/investigation-agent-memory.md#where-each-kind-of-state-goes).

## One JSON blob per checkpoint

One JSON blob per checkpoint through `memory.set` breaks recall. The embedded text is a JSON prefix, the claim sits past the embed clip, and questions abstain. `namespace.audit` flags this shape. [The warning on the investigation guide](../guides/investigation-agent-memory.md), and [optimize a namespace](../guides/optimize-namespace.md) for a namespace that already holds blobs. The reshape moves rows. It deletes nothing.

Only the start of a value is embedded. The excerpt is clipped at 1,200 characters. Put the claim first.

## Procedures, and what the last run did

A procedure stores reusable steps and the transitions between them. `procedure.match` finds procedures for the current situation. `procedure.record_run` reports the path and the outcome, failed attempts included, so a later agent can see where earlier runs got stuck. The [learnings review queue](../features/memory/procedures-and-learnings.md#learnings-review-queue) holds candidate facts for a reviewer. `learnings.list` and `learnings.review` are served over HTTP, not over MCP. The SDK and `loom learnings` reach them. [Procedures and learnings](../features/memory/procedures-and-learnings.md).

Check the procedure's trust status and its prior outcomes before following it, and check the current runbook revision. The agent runs the steps. ClickHouse Loom stores the graph and the reported runs.

## Runbooks that name code

A runbook stored as a knowledge document can name code with anchors. When a trunk commit changes that code, ClickHouse Loom marks the section, and a later read of the section says so. [Living documents](../features/living-documents.md).

That mark needs the repository in the code index. The finding handoff above does not. A caller who can read the document but not the repository is told that the section may be stale, and nothing of which symbol changed.

A section that still describes the code after the change is confirmed with `knowledge.update_metadata`, not rewritten. A section your own unmerged branch already changes is not confirmed: the mark clears when that change reaches trunk.

## A live query when the alert fires

A Prometheus-compatible API can be a live source of engine `promql`. Its operations are approved query templates. A call sends `start`, `end` and `step` to a range template, and ClickHouse Loom adds the source's enforced label matchers before the request. [PromQL sources](../features/live-queries.md#promql-sources). Registration is in [the PromQL guide](../guides/live-promql-registration.md). Those registration operations are experimental.

The template is the query someone approved. It is not a search over past incidents. The findings stay in memory. The template reads the series now.

## When another tool fits better

ClickHouse Loom does not page anyone, route an escalation or open an incident in another system. A runbook that must stay a file reviewed like code stays in the repository. Indexing that repository is what lets a section that names code be marked. Without the index, the file is not marked, and the memory handoff still works.

A status page or a chat channel is where people coordinate the live incident. ClickHouse Loom holds the finding, the runbook section and the procedure runs the next agent searches.
