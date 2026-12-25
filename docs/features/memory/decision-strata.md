---
description: Draw a namespace's own sample of mined decisions and documents per origin, by a stated rule, to measure decision mining on the data it serves.
seo:
  title: Deployment decision strata
---

# Deployment decision strata

The [public decision stratum](../../benchmarks/decision-strata.md) measures decision
mining on a shared corpus. A deployment decision stratum measures it on a namespace's own
data: a sample of the decisions the miner wrote and of the documents it read, drawn per
origin (`meeting`, `chat`, `email`, `issue`, `document`) by a rule the sample records. The
namespace admin who draws it, the measurement owner, holds one task at a time; a task
reads back the rule it was drawn by, a sentence that states it, and how far each origin
got.

## The rule and its defaults

A draw takes a rule, every field optional:

| Field                  | Default                              | What it sets                                                              |
| ---------------------- | ------------------------------------ | ------------------------------------------------------------------------- |
| `origins`              | all five                             | the origins drawn                                                         |
| `precision_per_origin` | 100 (at most 500)                    | mined decisions drawn per origin, the precision sample                    |
| `documents_per_origin` | 30 (at most 200)                     | documents drawn per origin, the labelling sample                          |
| `linked`               | `true`                               | each sampled document's set takes up to 3 linked documents                |
| `since`, `until`       | the 90 days before now (at most 366) | the item-time window both samples are drawn from                          |
| `sources`              | every source that mines decisions    | the namespace's sources drawn from                                        |
| `seed`                 | a fresh one                          | the hash order; the same seed on the same data draws again the same items |

Each origin is drawn by its own share: its first rows in the order of a hash of the seed
and each decision's key or document's address. A small origin is never crowded out by a
large one; when an origin holds fewer items than the rule asks, its `short` count says by
how many. The documents are drawn from the documents alone, never from what the miner made
of them, so the labelling sample is fixed before any mined decision is shown.

A precision item is a mined decision, named by the document it was first said in and that
document's revision, with whether its mined version states a maker, an owner and a due
date. A labelling item is a document pinned at the revision live at the draw. With
`linked`, a sampled document of the namespace takes into its set up to 3 documents of the
namespace that its links name and no other set holds; every item of a set carries the
sampled document's `item_id` as `set_id`.

A rolling source is never drawn: its items expire within its window, and the labels with
them. Nor is a source whose decision mining is off.

The rule is answered with the task, with every default filled in, and as one sentence in
`rule_text`, for example:

```text
Per origin (meeting, chat), the first 100 mined decisions and the first 30 documents of
every source that mines decisions and is not rolling, with item time from 2027-01-01 to
2027-03-31, in the order of a hash of seed 4821 and each decision's key or document's
address; each sampled document's set adds up to 3 documents linked to it.
```

## Who acts

Every action takes the admin role on the namespace, as the other suite operations that
read a suite back do, and writes an audit row naming the action, the task and its state,
never an item.

- `draw` draws a new task by the rule. It is refused with 409 `task_open`, naming the
  open task, until that task is closed. A window that is empty or wider than 366 days is
  422 `window`; a source the namespace does not hold is 422 `unknown_source`.
- `get` reads a task: the latest when `task_id` is `''` (the open one, else the newest
  closed one). With `include_items` it lists the sampled items, a page at a time. A
  namespace that never drew answers `state: "none"`.
- `close` closes the task and keeps its rule and expiry. Closing a closed task answers it
  unchanged.

Each origin's progress reads the decisions and documents drawn, the linked documents
joined to sets, `short`, and `left`: the items whose address holds no live document now.

## What the measurement owner sees

An item is named by reference only: its address, revision and, for a decision, its memory
id and key, never its text. An item of the namespace is listed to any admin of it. A
document the namespace reads through its own access list (a mirrored source's per-item
copy) is listed only when the caller's own read would list it, by the same check every
knowledge read runs. It reads as the namespace with `access: per_item`, never as the
mirror. The page's items the caller's read does not admit are counted in `hidden_items`.

## Expiry, erasure and privacy removal

A task's rows expire 180 days after its draw. An erasure of a user removes the tasks they
drew. An erasure of the namespace removes its tasks, and one of a mirror it reads through
removes the items drawn from the mirror. A privacy removal of a document deletes the rows
pinned to its address, and a partial removal deletes the rows pinned to a removed
revision only. The erasure census counts the rows before and after.

`draw` and `close` answer 503 `rollout_incomplete` until every live server runs the
migration that adds the table: an older server's erasure and privacy removal would miss
it. `get` answers throughout.

## Where to use it

- `knowledge.suites.decision_sample`
  ([reference](../../reference/operations/knowledge.md#knowledgesuitesdecision_sample)):
  over HTTP, an SDK, or `loom call knowledge.suites.decision_sample` with the namespace
  and the action; it is not offered over MCP.
