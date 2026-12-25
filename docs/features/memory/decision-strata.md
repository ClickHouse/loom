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

Every `decision_sample` action takes the admin role on the namespace, as the other suite
operations that read a suite back do, and writes an audit row naming the action, the task
and its state, never an item.

- `draw` draws a new task by the rule. It is refused with 409 `task_open`, naming the
  open task, until that task is closed. A window that is empty or wider than 366 days is
  422 `window`; a source the namespace does not hold is 422 `unknown_source`.
- `get` reads a task: the latest when `task_id` is `''` (the open one, else the newest
  closed one), with its stored [report](#the-report). With `include_items` it lists the
  sampled items, a page at a time. A namespace that never drew answers `state: "none"`.
- `report` computes the task's figures, open or closed, stores them as its latest report
  and answers as `get` does.
- `close` closes the task and keeps its rule, expiry and report. Closing a closed task
  answers it unchanged.

Each origin's progress reads the decisions drawn and those a person's review stands on
(`precision_reviewed`), the documents drawn, the linked documents joined to sets, `short`,
and `left`: the items whose address holds no live document now. Every answer, `none`
included, names in `public_default_origins` the origins whose public stratum passed the
gate, the ones Loom ships decision mining on for.

## What the measurement owner sees

An item is named by reference only: its address, revision and, for a decision, its memory
id and key, never its text. An item of the namespace is listed to any admin of it. A
document the namespace reads through its own access list (a mirrored source's per-item
copy) is listed only when the caller's own read would list it, by the same check every
knowledge read runs. It reads as the namespace with `access: per_item`, never as the
mirror. The page's items the caller's read does not admit are counted in `hidden_items`.

## Labelling

Writers of the namespace label the sample with `knowledge.suites.decision_label`. A
labeller never needs the task id: `task_id` defaults to the namespace's open task, and
every answer names the task and its state (`open`, `closed`, or `none` when no task is
open). `list` with no open task answers `none`; every other action then answers 409
`task_closed`, as it does for a named task that is closed.

- `claim` takes up to `count` (1 to 10, default 5) sets of `item_kind`: documents to label
  (`labelling`, the default) or mined decisions to review (`precision`). A claim takes a
  whole set, every item of it, and only a set whose every item the caller's own read
  admits: an item of the namespace by the writer role, a per-item item when the
  caller's own list read finds it. No call reads another person's access. A labelling
  set seats two labellers, and a third only while one of its items has two labels that
  disagree, to adjudicate it; a precision item seats one reviewer, and none once a
  person's review of its decision stands. Each labeller meets the sets in their own
  order, and a claim reads the set's claims again after writing its own, so two
  labellers racing for the last seat are never both seated. A seat goes by when its
  claim was written, which can be before another claim sees it, so a claim can still
  lose its seat to a racing one; a label or adjudication by a holder past the seats it
  needs answers 409 `not_seated`. `none_left` says nothing more can be taken now.
- `list` reads the caller's claimed items of `item_kind`.
- `get` reads one claimed item by reference: its address, revision, set, the turns of
  its pinned revision, and the caller's label with its `label_version`. It never shows
  a mined decision. To the adjudicator it shows the item's adjudication, and while the
  item needs adjudication both labels, in `other_labels`.
- `label` stores the caller's gold decisions for one item: spans of its turns (or of its
  whole text when it has no turn map), the decision maker and owner as spans (a whole
  turn means its speaker), a due date, and pointers to where another item of the set
  states the same decision. The spans are checked against the pinned revision and each
  pointer against the set (422 `invalid_labels`, one line per problem in `lines`); a
  pointer may name an item not labelled yet. A label replaces the caller's earlier one
  only when `if_version` names its version (409 `stale`). A precision item is reviewed
  with `decision.review` instead (422 `review_in_queue`).
- `adjudicate` stores the item's final gold decisions, by the adjudicator of a set whose
  two labels of the item disagree (409 `not_disputed` when they agree), checked as a
  label is. A labeller who adjudicates, or an adjudicator who labels, is refused with
  403 `not_assigned`.
- `release` gives back the set holding the item, every item of it.

Two labels of an item agree when their decisions pair one to one by overlapping support,
and each pair names the same decision maker and owner, the same due date, and points to
the same other items. An item's settled gold is its adjudication, else the first of two
labels that agree. Each item reads `claimed`, `labelled` (the caller's label is in),
`agreed`, `needs_adjudication`, `adjudicated`, `reviewed` (a decision a person's review
stands on) or `drifted`.

Every action but `release` reads the caller's sets again. A set with an item the
caller's read no longer admits is released whole, which voids the caller's labels in it,
and the item then answers 403 `not_assigned`, as any item the caller holds no claim on
does, so the refusal says nothing of its access list. An item whose document moved past
its pinned revision is pinned again while no one labelled it, and reads `drifted` once
someone did: it is out of every figure, and a label or adjudication of it answers 409
`item_changed`. A label or adjudication whose own read pinned again the item, or an item
one of its pointers names, answers 409 `item_changed` too, with each new revision by
item in `revisions`, since its spans were read at the old revision: read the item again
and label it at the new one. A label holds spans, pointers and dates, never an item's
words. The labeller is the person the credential stands for; a credential with no
person behind it is refused with 403 `person_required`. Every other suite operation that
reads a suite back keeps the admin role. Each origin's progress also counts the items a
labeller holds, those both labellers labelled, and those the set's third holder wrote an
adjudication of, which still count if the two labels later agree.

## The report

`report` scores the task against the decision quality gate, per drawn origin, and answers
every figure with its counts (`hits` of `n`), its value, its Wilson 95% interval
(`ci_low`, `ci_high`) and its state:

| Figure                                                | Measured on                                                                                                 | Gate                        |
| ----------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- | --------------------------- |
| `decision_precision`                                  | the reviewed precision sample: decisions a person kept (confirmed or corrected) of those a review stands on | interval's low bound ≥ 0.85 |
| `maker_precision`, `owner_precision`, `due_precision` | the kept decisions whose mined version stated the field: those a correction left as they were               | ≥ 0.90                      |
| `decision_recall`                                     | the labelled documents' settled gold decisions a mined decision pairs with                                  | ≥ 0.60                      |
| `owner_recall`                                        | the paired gold decisions that name an owner, whose mined owner is that person                              | ≥ 0.60                      |
| `lineage_precision`                                   | the pairs of a set's documents a mined decision quotes together that state one decision                     | ≥ 0.90                      |
| `lineage_recall`                                      | the pairs of a set's documents whose gold states one decision, that one mined decision quotes together      | ≥ 0.70                      |

Precision comes from the precision sample alone: the mined decisions of a labelled
document are not a random sample of mined decisions. A people field counts only once
`decision.review` can correct it; until then its figure counts nothing. Recall counts the
documents with settled gold, live and not drifted; the lineage figures count only the sets
whose every such document has it. A mined decision pairs with a gold decision when one of
its quotes overlaps one of the gold decision's support spans: a quote's offsets, which count
in the whole text of the pinned revision, are first made relative to the turn that holds
their start.

A figure is `pass`, `fail` (below the gate), `too_few` or `not_measured`. A figure over
fewer than 30 items, none included, reads `too_few` and never fails, so a fresh task, or an
origin with no reviews or settled labels, is below nothing. `below_gate` lists the origins
with a figure that fails, and `by_source` gives decision precision and recall per source,
gated the same way. A per-item document counts in the figures and is never named.

The latest report is stored with the task, and `get` answers it as it was computed, with
`reported_at`; before the first report the figures are empty and `reported_at` is null.
Neither action changes a setting, a source or a default: whether a namespace keeps mining
an origin is its admin's call. Per origin, the gauge `loom.decision.stratum.below_gate`
counts the namespaces whose open task's latest report has that origin below the gate, and
[LoomDecisionQualityBelowGate](../../operations/alerts.md#loomdecisionqualitybelowgate)
fires on it; closing the task takes its namespace out of the count.

## In the dashboard

Two places act on the same task: **Sample** mode of the Review queue's Meetings and chat
tab (its **Queue** and **Sample** switch), and the **Decision labelling** tab of the
Regression suites page. Each reads the picked namespace, or the shared collection its
address names. Every control a role cannot use stays visible, unavailable with the role
it needs.

- **Draw and close.** An admin of the namespace draws a task with **Draw a sample** in
  either place. The dialog starts at the defaults above, every source that mines
  decisions and no seed, and after the draw shows the rule's sentence. Both places show
  each origin's progress and **Close task**, which asks first.
- **Review sampled decisions.** In Sample mode a writer takes sampled decisions with
  **Take 5 decisions**. A meeting or chat decision opens the tab's own decision row with
  its review actions; a decision the queue does not list (an email, issue or document
  decision, or one that no longer waits) opens in the memory drawer, which offers the
  same review actions. Each reads **Reviewed** once a person's review stands on it, and
  goes back with **Give back**.
- **Label documents.** In Decision labelling a writer takes whole sets with **Take sets**
  and opens a document of a set with **Label**. The form shows the document's turns, or
  its paragraphs when it has none, and never a mined decision. Text the original hid shows
  dimmed under a line that says so, and struck through where agents do not read it, as on
  the Documents page. Each decision is a row.
  **Supports**, **Decided by this speaker** and **Owner is this speaker** act with a
  whole turn. **Mark text** opens a turn's text, where a selection made with the keyboard
  or a pointer is taken by **Add as support**, **Set as decision maker** and **Set as
  owner**. **Same decision as…** opens another document of the set, whose **Same decision
  here** points to it. **Save** sends the label. The third holder of a set whose two
  labels of an item disagree sees both and sends the final list with **Adjudicate**.
  **Give back** returns the whole set after asking.
- **Refusals keep the draft.** A problem with one decision shows on its row, and a
  decision with no place it is stated is caught before it is sent. A label saved in
  another tab or window offers **Reload**, which shows the saved label and lets the next
  **Save** replace it. A document that changed since it was read offers **Read it
  again**; a document that changed after it was labelled, or a closed task, turns
  **Save** unavailable with the reason. Leaving the page, opening another document or
  switching tabs with unsaved edits asks first.
- **Report.** In Decision labelling an admin computes a report with **Report**: a table
  per origin, each figure as its value and interval with its state, the per-source
  table, and the origins Loom's public stratum passed. The stored latest report shows
  with when it was computed. For the namespace's admins, the **Decision quality** card
  under **This namespace's memory** on the Health page shows the stored report's
  decision precision and recall per origin, and never computes one.

A writer reaches Decision labelling from **Decision labelling** in a shared collection's
menu on the Documents page, and from Sample mode's **Label documents**. Decision
labelling's **Review sampled decisions** opens Sample mode. Each of these links keeps
the collection. The dashboard holds no role on a collection, so on one the server
decides: a refused `get` leaves the writer's part, with the admin controls unavailable.

## Expiry, erasure and privacy removal

A task's rows expire 180 days after its draw. An erasure of a user removes the tasks they
drew, and their claims, labels and adjudications: the sets they held return to the pool.
An erasure of the namespace removes its tasks, and one of a mirror it reads through
removes the items drawn from the mirror, with their labels. A privacy removal of a
document deletes the rows pinned to its address, its claims and labels among them, and a
partial removal deletes the rows pinned to a removed revision only. The erasure census
counts the rows before and after.

`draw`, `report`, `close` and every labelling action answer 503 `rollout_incomplete` until
every live server runs the migration that adds the table: an older server's erasure and
privacy removal would miss it. `get` answers throughout.

## Where to use it

- `knowledge.suites.decision_sample`
  ([reference](../../reference/operations/knowledge.md#knowledgesuitesdecision_sample)):
  the dashboard's Decision labelling tab draws, reports on and closes a task, Sample mode
  draws and closes one, and the Health page's Decision quality card reads its stored
  report
  ([in the dashboard](#in-the-dashboard)); `loom call knowledge.suites.decision_sample`
  with the namespace and the action (`draw`, `get`, `report` or `close`). It is not
  offered over MCP.
- `knowledge.suites.decision_label`
  ([reference](../../reference/operations/knowledge.md#knowledgesuitesdecision_label)):
  the dashboard's Decision labelling tab and Sample mode, under the labeller's own sign-in;
  `loom call knowledge.suites.decision_label` with the namespace and the action, under the
  labeller's own credential. It is not offered over MCP.
