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
| `sources`              | every source a draw takes            | the namespace's sources drawn from                                        |
| `seed`                 | a fresh one (at most 2^53 - 1)       | the hash order; the same seed on the same data draws again the same items |

Each origin is drawn by its own share: its first rows in the order of a hash of the seed
and each decision's key or document's address. A small origin is never crowded out by a
large one; when an origin holds fewer items than the rule asks, its `short` count says by
how many. A document's origin is read from its metadata as decision mining reads it once
every live server serves the `email` and `issue` origins: an email thread reads `email`
and an issue thread `issue`. A decision whose first edge was written before then holds
`chat` for either thread and is drawn in that share. The documents are drawn from the
documents alone, never from what the miner made of them, so the labelling sample is fixed
before any mined decision is shown. A document that holds a passage reads leave out
([hidden text](../knowledge.md#hidden-text)), such as an HTML comment or a held secret,
is not drawn and joins no set, and its origin's share is taken from the rest: a report
scores no such document (see [the report](#the-report)). A hidden slide or sheet is
served, so its document is drawn.

Both samples take their window by item time: a meeting's start when its copy records one,
else the date its source last changed the item. A mined decision is dated by the first
dated item it was said in; a document whose source records no date, by when Loom wrote it.

Both samples are drawn from what the caller's own reads serve. A document the caller's
list leaves out under its label
([lapsed removals](../../architecture/labels.md#lapsed-removals)), or a copy the reads
withhold while its [assigned source](../knowledge.md#a-source-assigned-to-a-worker-subject)
goes unverified, is not drawn, and neither is a mined decision first said in such a
document; each origin's share is taken from the rest. A mined decision whose record the
caller cannot read is left out after its share is taken, and its origin reads short. So
is one whose mined row the caller cannot read, whoever's record now holds its key. The
precision sample also draws the decisions mined from the namespace's per-item documents,
which its one live mirror holds
([per-item decisions](../../architecture/decision-lineage.md#per-item-decisions)): one is
drawn only when the current access list of the item it governs from admits the caller,
and one the list refuses is left out after its share is taken. A drawn per-item decision
is reviewed with `decision.review`, which stores the review in the mirror beside the
decision, by a person its item's list admits who writes the namespace or took part in
that item
([reviewing per-item decisions](../tasks-and-decisions.md#reviewing-per-item-decisions)).
Its standing review counts, in `precision_reviewed` and in a report's answer, only for a
caller the current lists of the item it governs from and of the copy it was first said in
both admit, and is read only for such a caller; the stored report counts no per-item item
([per-item items](#per-item-items)). A decision moved from the mirror into the namespace
([path changes](../../architecture/decision-lineage.md#path-changes)) is drawn and
reviewed as the namespace's, and a standing review of it counts in `precision_reviewed`
for every admin whose label admits its row; while the move holds it in both, it is drawn
once, as the namespace's. Its item still names the per-item copy it was first said in,
which no reader is admitted to once its source is collection-wide, so it is listed to no
one, not claimed, and, as a per-item item, counted in no figure, the stored report's or
any caller's. A narrowing takes a decision of the namespace's own documents out of the
namespace into the mirror, with its edges and review records: whole, with its id, or a
part of it copied under a new id ([narrowing a
source](../../architecture/decision-lineage.md#narrowing-a-source)). Each precision item
of the namespace is read in the mirror too, by its key and id, whatever the key. An item
drawn before then names the decision at the key it left: one that moved whole and kept its
key, as it does until every live server moves it under an item's key, and as a decision of
an item's key does when narrowed back to that item (one a widening brought into the
namespace), is read in the mirror at that key, and is listed and counted as the decision
in the mirror is below. Any other such item names a key and id no store holds: it is
listed to no one, not claimed, and its review counts in no figure. The decision in the
mirror, whatever its key, is a decision drawn from the mirror whose item names the
namespace's document it was first said in: it is listed, and its review is read and
counts, in `precision_reviewed` and in a report's answer, only for a caller the list of
the item it governs from admits, never in the stored report.

A precision item is a mined decision, named by the document it was first said in and that
document's revision. A labelling item is a document pinned at the revision live at the
draw. With `linked`, a sampled document of the namespace takes into its set up to 3
documents of the namespace that its links name and no other set holds, whatever spelling
of the linked address a document is stored at. A link is followed only when the caller's
label admits it, as a document is: a link carries the label of the document that states
it. Every item of a set carries the sampled document's `item_id` as `set_id`.

A draw takes every source that is not rolling and either mines decisions or is mirrored,
and no other: a source that is not mirrored and whose decision mining is off is not drawn.
A mirrored source's per-item documents are drawn whether or not it mines, so that a
report's answer to an admin their lists admit also measures the decisions mining leaves
in them; the stored report counts none of them ([per-item items](#per-item-items)). A
[rolling source](../../architecture/source-governance.md#rolling-sources) is never drawn:
what it holds expires, and the labels with it.

The rule is answered with the task, with every default filled in, and as one sentence in
`rule_text`, for example:

```text
Per origin (meeting, chat), the first 100 mined decisions and the first 30 documents of
every source that is not rolling and either mines decisions or is mirrored, with item time
from 2027-01-01 to 2027-03-31, in the order of a hash of seed 4821 and each decision's key
or document's address; each sampled document's set adds up to 3 documents linked to it.
```

## Who acts

Every `decision_sample` action takes the admin role on the namespace, as the other suite
operations that read a suite back do, and writes an audit row naming the action, the task
and its state, never an item.

- `draw` draws a new task by the rule. It is refused with 409 `task_open`, naming the
  open task, until that task is closed. A window that is empty or wider than 366 days is
  422 `window`; a source the namespace does not hold is 422 `unknown_source`. While
  another draw of the namespace runs, a draw answers 503 `draw_busy`, and while the access
  lists that decide which per-item decisions the caller reads cannot be read, 503
  `mirror_unread`, rather than a sample drawn without them: retry after `retry_after_s`.
- `get` reads a task: the latest when `task_id` is `''` (the open one, else the newest
  closed one), with its stored [report](#the-report). With `include_items` it lists the
  sampled items the caller's read admits, a page of `limit` at a time
  ([what the measurement owner sees](#what-the-measurement-owner-sees)). A namespace that
  never drew answers `state: "none"`.
- `report` computes the task's figures, open or closed, stores them as its latest report
  and answers as `get` does, with the items and decisions that carry a label the caller's
  label admits, and the per-item items and decisions the caller's access list admits,
  added for the caller alone ([items that carry a label](#items-that-carry-a-label),
  [per-item items](#per-item-items)).
- `close` closes the task and keeps its rule, expiry and report. Closing a closed task
  answers it unchanged.

Each origin's progress reads the decisions drawn and those a person's review stands on as
the caller reads them (`precision_reviewed`): a review of a decision the namespace stores
counts while the caller's label admits its row, and one of a decision its mirror stores
only while the lists that admit the decision admit the caller, so an admin those lists
refuse reads the count as with no review, as an admin whose label leaves a decision out
does. A decision whose review in the mirror was left unread because a copy's access
could not be checked now, and on which no review read stands, is counted in
`precision_unread`. A check of the lists that cannot read them answers 503 rather than
count, and a draw, which reads its answer's progress before it stores the task, answers
503 `mirror_unread` then and stores nothing.
Progress also reads the documents drawn, the linked documents joined to sets,
`short`, and `left`: the items of the namespace whose address holds no live document the
caller's own read serves now, so a document the caller's label leaves out, or a copy the
reads withhold, counts as left. A per-item item never counts as left, for any caller:
whether a mirrored copy was removed is shown to no one, as a mirrored source's removed
count is not
([access lists](../../architecture/access-lists.md#what-a-reader-of-the-namespace-is-shown)).
Every answer, `none` included, names in `public_default_origins` the origins whose public
stratum passed the gate, the ones Loom ships decision mining on for.

## What the measurement owner sees

An item is named by reference only: its address, revision and, for a decision, its memory
id and key, never its text. An item of the namespace is listed to an admin of it whose
reads keep its document, deleted or not, under the document's label, as a list of the
namespace keeps it, and do not withhold its copy. A document a labelled write moved into
the namespace's derived shadow is judged by its row there, not by the tombstone the move
left: its item is listed only to a caller who reads that row's label. A document the
namespace reads through its own access list (a mirrored source's per-item copy) is listed
only when the caller's access list admits that copy now, by the check a get of the copy
runs at its exact address. It reads as the namespace with `access: per_item`, never as the
mirror. A decision is listed only while the caller's reads also serve the decision it
sampled, as a read of it by memory id does: the miner's live row at its key still holds
the sampled memory id, the caller's label admits that row, and it is not past its expiry.
Its item is hidden once that decision is purged or deleted, whichever writer's record
holds the key, once the miner holds the key under a new memory id, whose review never
counts for the item, while the row carries a removal the caller does not hold, and once
the row's expiry has passed. A per-item decision is listed only while its mirror is still
the namespace's live one and the current access list of the item it governs from admits
the caller.

A page holds up to `limit` items (1 to 100, default 50) the caller's read admits, in item
id order: it reads on past the items that read does not admit until it holds `limit` and
another admitted item follows, or the items end. Its `next_cursor` stands at the last item
it lists, and is `''` once no item the caller's read admits follows, so no page is empty
while it names a next one, and nothing in an answer counts or names an item the caller's
read leaves out. The cursor is sealed, and reads on only for the caller that was answered
it and for the same task: a cursor of another caller or task, or one edited, answers 422
`CURSOR_INVALID`, and the caller starts again without one. A `draw` takes no cursor (422).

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
  person's review of its decision stands. A claim of a set two already hold to label
  holds it to adjudicate, and its holder keeps that role: having seen both labels, they
  never take a labeller's seat that a release frees. Each labeller meets the sets in
  their own order, and a claim reads the set's claims again after writing its own, so
  two labellers racing for the last seat are never both seated. A seat goes by when its
  claim was written, which can be before another claim sees it, so a claim can still
  lose its seat to a racing one; a label or adjudication by a holder past the seats it
  needs answers 409 `not_seated`. A claim reads the sets it may take in the caller's
  order, past the sets the caller's read does not admit, judges at most 256 of those it
  admits, and stops at the last set it took once it took `count`, else at the last it
  judged: always a set the caller's read admits. Its `next_cursor` carries that place,
  sealed: pass it as `cursor` and the next claim reads on from there. It is `''` once no
  set the caller's read admits follows, and `none_left` says the claim took nothing and
  no such set is left past `cursor`, so nothing there can be taken now. Neither tells of
  a set the caller's read refuses. The cursor reads on only for the caller that was
  answered it, for a claim of the same task and `item_kind`: any other, a `list`
  cursor among them, answers 422 `CURSOR_INVALID`, and the caller starts again without
  one.
- `list` reads the caller's claimed items of `item_kind`, a page of `limit` sets by set
  id (1 to 50, default 20). It reads the sets again before it answers, as every action
  but `release` does, and reads on past the sets that releases until the page holds
  `limit` sets the caller keeps; its `next_cursor`, sealed as a claim's is, stands at
  the last of them. Pass it as `cursor` for the next page: it reads on only for a
  `list` by the same caller of the same task and `item_kind`.
- `get`, `label`, `adjudicate` and `release` need `item_id` (422 without it).
- `get` reads one claimed item by reference: its address, revision, set, the turns of
  its pinned revision, and the caller's label with its `label_version`. It never shows
  a mined decision. To the adjudicator it shows the item's adjudication and, for an item
  whose two labels disagree, both labels in `other_labels`, also once it is adjudicated:
  the adjudicator may still replace the adjudication with `if_version`.
- `label` stores the caller's gold decisions for one item: spans of its turns (or of its
  whole text when it has no turn map), the decision maker and owner as spans (a whole
  turn means its speaker), a due date, and pointers to where another item of the set
  states the same decision. The spans are checked against the pinned revision and each
  pointer against the set (422 `invalid_labels`, one line per problem in `lines`); a
  pointer may name an item not labelled yet. `revisions` names the revision each item
  the label is read from was read at, by item id, as `get` and `list` answer it: the
  item's own and that of every item a pointer names; one it does not name is a line of
  `invalid_labels`. A label replaces the caller's earlier one only when `if_version`
  names its version (409 `stale`), and only until the item's other label is in (409
  `both_labelled`): from then on only the adjudicator settles the item, so a labeller
  shown whether the two agree never rewrites theirs to match. A precision item is
  reviewed with `decision.review` instead (422 `review_in_queue`).
- `adjudicate` stores the item's final gold decisions, by the adjudicator of a set whose
  two labels of the item disagree (409 `not_disputed` when they agree), checked as a
  label is. A labeller who adjudicates, or an adjudicator who labels, is refused with
  403 `not_assigned`.
- `release` gives back the set holding the item, every item of it.

Two labels of an item agree when their decisions pair one to one by overlapping support,
and each pair names the same decision maker and owner, the same due date, and points to
the same other items. A span of an item's whole text counts the characters of the text a
read serves, without the passages reads leave out
([hidden text](../knowledge.md#hidden-text)). A span in a turn counts the stored text by
the turn map's offsets, with those passages read as blanks. A `knowledge.get` with
`include_hidden` serves those offsets as its turn ranges; a default read serves each
turn's range in its own `content`, where a passage inside the turn is left out, not
blanked. A name a span marks is read from that text, so none is read from a hidden
passage. The text is read at the item's pinned revision: a copy the reads withhold, and a
document now at another revision, hold no text here. An item's settled gold is its
adjudication, else the first of two labels that agree. Each item reads `claimed`,
`labelled` (the caller's label is in), `agreed`, `needs_adjudication`, `adjudicated`,
`reviewed` (a decision a person's review stands on) or `drifted`.

Every action but `release` reads the caller's sets again. A set with an item the
caller's read no longer admits is released whole, which voids the caller's labels in it,
and the item then answers 403 `not_assigned`, as any item the caller holds no claim on
does, so the refusal says nothing of its access list. A sampled document that moved past
its pinned revision is pinned again while no one labelled it, and reads `drifted` once
someone did, as does one a holder labelled at another revision than its pinned one (a
label written while another read pinned it again): it is out of every figure, and a
label or adjudication of it answers 409 `item_changed`, as does one with a pointer to it,
or to an item whose document is gone, of any origin, naming each such item in `items`: no
read serves its pinned revision for the pointer's span to be checked in, so point to
another item of the set that states the decision. A sampled decision keeps the revision
it was mined from. A label or adjudication of an item, or with a pointer to one, now
pinned at another revision than its `revisions` names answers 409 `item_changed` too,
whoever's read pinned it again, with each pinned revision by item in `revisions`, since
its spans were read in other text: read the item again and label it at that revision.
Every row an action writes names its item's address. A claim, label or adjudication row
also names its labeller and the writer the call reads as, and pinning an item again or
marking it drifted copies the item's row, with the person who drew it. So an action that
would write a row answers 409 `ERASURE_RUNNING` while an erasure of the namespace or of
the item's namespace, of the labeller or of that writer, or for a copy of the person who
drew it, runs or has finished since the action began. A claim writes its copies and its
claims in one insert, so a claim refused this way claims nothing. A label holds spans,
pointers and dates, never an item's words. The labeller is the person the credential
stands for; a credential with no person behind it is refused with 403 `person_required`.
Every other suite operation that reads a suite back keeps the admin role. Each origin's
progress also counts the items a labeller holds, those both labellers labelled, and those
the set's adjudicator wrote an adjudication of, which still count if the two labels later
agree.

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
document are not a random sample of mined decisions. A review stands on the decision, not
on the document it was first said in, so the stored decision precision counts every
decision of the namespace's own items that `precision_reviewed` counts, one whose
document is gone included. The review of a per-item item's decision, read where the
decision is stored, in the namespace or in the item's mirror, counts only in a report's
answer to a caller its item's list admits ([per-item items](#per-item-items)), and so
does the review of a decision of the namespace's own documents that a narrowing took
into the mirror. A people
figure counts each kept decision whose mined version stated the field, and counts it as a
miss when a standing correction (`decision.review`) changed that field on the way to the
decision's current content. A field a correction set that the mined version did not state
counts nothing. Recall counts the documents with settled gold, live and not drifted; the
lineage figures count only the sets whose every document, counted or not, has it. A
document whose pinned revision holds a passage reads leave out
([hidden text](../knowledge.md#hidden-text)) counts in no figure either, even once a
person shows the passage: the miner stores the quotes of a text read without the passage
with no offsets, and a span of the whole text counts the served text where a located quote
counts the stored text. The draw takes no such document; the report leaves out one whose
passage was marked after it was drawn, reading the revision's hidden-passage list, not
its text.

A document the figures leave out still has its gold settled, and the `same_as` pointers
to and from that gold still join decisions, so two counted documents that each point to
it are still read as stating one decision. Its names are read only while it is live at its
pinned revision: a gone or drifted document settles only where its two labels agree
without reading a name, or by its adjudication, and until it settles its set counts in no
lineage figure. A gold decision whose `same_as` points to an item with no settled gold,
left out or still being labelled, counts in no figure until that item settles: whether it
states the decision another such gold decision states is not known, so a mined decision
quoting both would pair with one and read the other as missed.

A mined decision pairs with a gold decision when one of its quotes overlaps one of the
gold decision's support spans: a quote's offsets, which count in the whole text of the
pinned revision, are first made relative to the turn that holds their start. Gold relates
documents within one set only, so a mined decision that quotes documents of several sets
is matched in each set apart. A mined decision whose record the caller's reads do not
return pairs with no gold and counts in no figure, as the draw leaves it out of the
precision sample. A person a gold span marks, such as the owner `owner_recall` compares,
is read from the item's text as two labels' names are, so none is read from a hidden
passage.

A figure is `pass`, `fail` (below the gate) or `too_few`. A figure over fewer than 30
items, none included, reads `too_few` and never fails, so a fresh task, or an origin with
no reviews or settled labels, is below nothing. `below_gate` lists the origins with a
figure that fails, and `by_source` gives decision precision and recall per source, gated
the same way.

The latest report is stored with the task, and `get` answers it as it was computed, with
`reported_at`; before the first report the figures are empty and `reported_at` is null.
Neither action changes a setting, a source or a default: whether a namespace keeps mining
an origin is its admin's call. Per origin, the gauge `loom.decision.stratum.below_gate`
counts the namespaces whose open task's latest stored report has that origin below the
gate, and
[LoomDecisionQualityBelowGate](../../operations/alerts.md#loomdecisionqualitybelowgate)
fires on it; closing the task, or its expiry, takes its namespace out of the count. The
stored report counts no item that carries a label and no per-item item
([items that carry a label](#items-that-carry-a-label),
[per-item items](#per-item-items)), so the gauge reads figures over the items every admin
of the namespace reads alone: an origin whose sample holds such items measures fewer items
than the rule states, and one whose drawn items are all such items reads `too_few` and
never fails.

### Items that carry a label

An item or decision carries a label when not every reader of the namespace reads it: its
row is stored with a label set or in the namespace's shadow, or carries a removal
([labels](../../architecture/labels.md#reading-labelled-rows)). A labelling item is judged
by its document's head at the head's revision, and one whose label columns that read did
not return counts as carrying a label. A precision item is judged by the head of the
decision it sampled. A mined decision is judged by one record of its key, read whatever
the reporting admin reads: the extractor's, else the first by writer, judged by its own
label and by its writer's memory row at the key, as the reads judge it; under the Postgres
memory authority the key's one head, judged by its writer's memory row. A report counts a
mined decision for its caller only while the caller reads that record: an admin who reads
only another writer's record at the key, the extractor's carrying a removal they do not
hold, stores what an admin who reads both stores, and is answered the stored report's
figures for the decision. The stored report counts none of them: the gold of an item that
carries a label counts neither as found nor as missed, a precision item whose decision
carries one counts in no precision figure, and a mined decision that carries one pairs
with no gold. Such an item's gold still settles where its two labels agree without reading
a name, or by its adjudication, as a gone document's does. So the figures `get` answers,
the gauge and the alert read are the same whichever admin reports, and count nothing an
admin's label could refuse.

A mined decision can carry a removal its document does not: its placement, or its
comparison with another link scope's decisions, passes one on
([mined decisions](../../architecture/labels.md#mined-decisions)). The gold such a
decision finds on an item that carries no label reads as missed in the stored report, so
in a namespace that uses removals the stored recall figures are a lower bound. The answer
to a report by an admin who reads the decision's record counts it.

The answer to `report` adds, for its caller alone, the items and decisions that carry a
label the caller's label admits, read as the caller's other reads read them, and counts
those that enter a figure in `caller_counted`, as it counts per-item items. A report whose
caller's label rests on state it could not read (the org's removals, or a grant the check
needs) answers 503 `label_state_unavailable`, before it reads the task, and stores no
report: the answer would read the gold of an item the caller reads as missed. A report
reads the namespace's own documents, memory heads and decision records, none of its
derived shadow's, so a shadow's label sets or item lists that could not be read change
nothing it counts. A report an earlier build stored counts what its reporter read, items
and decisions that carry a label included, until an admin of the namespace reports again.

### Per-item items

A per-item item is one drawn from a mirror's document: a labelling item of a per-item
copy, or a precision item first said in one. A per-item decision is one the namespace's
mirror holds, mined from a per-item document. The stored report counts neither: a
per-item item's gold counts neither as found nor as missed, its review counts in no
precision figure, and no per-item decision pairs with any gold. So the figures `get`
answers, the gauge and the alert read are the same for every admin of the namespace, and
count nothing an admin's access list could refuse.

A per-item item still takes its place in its origin's share: a draw takes each origin's
first `documents_per_origin` documents of the namespace and its live mirrors alike, and
its first `precision_per_origin` decisions whatever document each was first said in, the
per-item decisions its live mirror holds included, in one hash order. So the stored
figures measure fewer items than `rule_text` states, by the per-item items drawn, and an
origin whose drawn items are all per-item has no item in them and reads `too_few` there.
Only a report's answer to an admin the items' lists admit measures them.

The answer to `report` adds, for its caller alone, the per-item items whose copy the
caller's access list admits now, by the check a get of the copy runs, and the per-item
decisions the list of the item each governs from admits the caller to
([per-item decisions](../../architecture/decision-lineage.md#per-item-decisions)). It
names in `caller_counted` how many of those items and decisions enter a figure: a
precision item a review stands on, an item of the namespace's own whose decision a
narrowing took into the mirror included, a labelling item with a settled gold decision
recall counts, and a per-item decision that pairs with one. A labelling item whose settled gold
is empty, or a decision that pairs with no gold, moves no figure and is not counted.
While `caller_counted` is above 0, the answer's figures, `by_source` and `below_gate`
count them and differ from the stored report's; at 0 they are the stored report's.
Those checks count and serve nothing: they mark no answer, and their reads, the mirror's
decisions included, are counted in no part of `Server-Timing`, so every caller the lists
refuse gets the same answer whatever per-item decisions quote the task's documents. A
check whose read fails answers 503 and stores no report: a count it did not take would
read as a refusal. A copy past its source's recheck age that gets no live answer from its
source is neither counted nor refused. The answer leaves out each per-item item drawn
from it, each sampled decision governed from it, and each per-item item quoted by a
per-item decision governed from it, whose gold then reads neither as found nor as missed,
unless the namespace's read keeps that decision too under its key and id, as while a move
holds it in both stores. `caller_unchecked` counts the items a figure might count once
the copy is confirmed: a precision item drawn from such a copy, whatever its review, and
one only its decision's governing copy left out while no review read stands on it, since
the review of a decision the mirror stores is read only for a caller the lists admit;
and a labelling item whose gold holds a decision recall counts. One quoted by an
unchecked decision is an item the report scores, live at its pinned revision. One left
out for its own copy counts while it is not marked drifted: the check reads a copy's
stored row before it can withhold it and refuses a removed one, so a withheld copy's
document was stored when the check read it. The report takes only the copy's address
from that read, so whether it is still at its pinned revision is not known. No name in
its text is read either, so its labels settle as they would were every name they
compare the same person's: two labels that mark its owner at different spans count it.
`get` answers 0, and each origin's progress counts the reviews it left unread in
`precision_unread`; a later read, after the source syncs, reads those reviews. No reply
names a per-item item's address.

The answer adds per-item items only from the namespace's one live mirror, the one whose
per-item decisions a read of the namespace folds in, and per-item decisions only from
it. With several live mirrors, or until every live server reads per-item decisions, it
adds none and counts no per-item decision, so its figures are the stored ones: with no
decision read, a per-item item's gold would read as missed. A per-item item drawn from
another mirror is not added either. A draw takes the per-item documents of every live
mirror in each state; their items count, in a caller's answer, once the mirror they were
drawn from is the namespace's one live mirror and every live server reads per-item
decisions.

A decision a widening moves from the namespace's mirror into the namespace is held in
both, under one key and memory id, from its copy until the mirror's copy is purged
([path changes](../../architecture/decision-lineage.md#path-changes)). Once the switch to
collection-wide is stored, no access list admits the source's per-item copies, so a
report's answer adds neither the per-item document nor a decision that quotes it. A
report whose checks admitted the copy before the switch was stored can read the decision
in both stores, and matches it at most once: its answer adds no per-item decision that
the caller's read of the namespace keeps under its key and memory id, so the namespace's
copy is the one matched, as a draw takes it, and `caller_counted` counts it as it counts
the namespace's other decisions. For a caller whose read hides the namespace's copy, the
mirror's copy counts. The stored report counts neither.

## From a terminal

`loom suites decisions` runs a task from the SDK's CLI. Every action takes `--json`, a
write is a dry run until `--apply`, and no command needs the task id: `--task` defaults
to the open task for `label`, and to the latest one for `sample` and `report`. With
`--json`, `--list` and `--claim` print one answer that holds the items of every call
they made.

The measurement owner draws the sample and follows it:

```console
$ loom suites decisions sample --namespace <ns> --origins meeting,chat
$ loom suites decisions sample --namespace <ns> --origins meeting,chat --apply
$ loom suites decisions sample --namespace <ns> --status
```

Without `--apply`, the draw prints the rule it would send, each field left out marked as
its default; with it, the task's id and `rule_text`. `--status` prints the task's state,
its rule, each origin's progress and when it was last reported, and how many decision
reviews could not be read because an access check could not be made now
(`precision_unread`), to read the task again after the source syncs.

A labeller claims sets, writes an item's label file, edits it and submits it:

```console
$ loom suites decisions label --namespace <ns> --claim 2 --apply
$ loom suites decisions label --namespace <ns> --list
$ loom suites decisions label --namespace <ns> --item <item_id> --out label.json
$ loom suites decisions label --namespace <ns> --item <item_id> --submit label.json --apply
```

In order:

1. `--claim N` reads on past the sets you may not take until it took N sets or none is
   left. When a call fails after an earlier one took sets, those stay yours: the command
   prints them before the error and exits 1. A call cut by the network may have taken
   sets too, so `--list` prints every item you hold, page after page.
2. `--item` alone prints the item by reference, never its text: its address and
   revision, its set, its turn count, your label with its `label_version` and, for an
   item you adjudicate whose two labels disagree, both labels, also once you adjudicated
   it. `--out` writes the file `--submit` takes, readable by its owner alone:
   `{"if_version": <label_version>, "revisions": {<item_id>: <revision>}, "decisions": [...]}`,
   with the revision each item of the set was read at, in whose text the decisions' spans
   count, and the decisions in the shape `label` takes.
3. Edit the decisions in the file. `--submit` sends them with the file's `revisions` and
   `if_version`, or the version `--if-version` names, and `--adjudicate` sends them as
   the item's adjudication. After a save, set `if_version` in the file to the version the
   command prints before the next change.

A submit of an older version is refused 409 `stale`, and one whose label is read from an
item pinned since at another revision 409 `item_changed`; for either, the command prints
how to read the saved label into another file, to move your edits to it. A decision that
points to an item whose document changed since it was labelled is refused with each such
item named: point to another item of the set. `--claim N --precision` claims mined
decisions instead, which `loom review` reviews. `--release` gives back the set that holds
an item, every item of it, and voids your labels in it.

The measurement owner then reports, and closes the task once it is done:

```console
$ loom suites decisions report --namespace <ns>
$ loom suites decisions sample --namespace <ns> --close --apply
```

`report` prints a table per origin, each figure with its counts, value, interval and
state, then the figures per source, the origins below the gate and the origins Loom's
public stratum passed. A report that left items out because a copy's access could not
be checked now says how many (`caller_unchecked`), to run the report again after the
source syncs. It changes no setting, so it takes no `--apply`. Against a server
that does not have these operations, each command that calls the server prints "This
server does not have decision labelling yet." and exits 1.

## In the dashboard

Two places act on the same task: **Sample** mode of the Review queue's Decisions tab (its
**Queue** and **Sample** switch), and the **Decision labelling** tab of the Regression
suites page. Each reads the picked namespace, or the shared collection its
address names. Every control a role cannot use stays visible, unavailable with the role
it needs.

- **Draw and close.** An admin of the namespace draws a task with **Draw a sample** in
  either place. The dialog starts at the defaults above, every source a draw takes and
  no seed, and after the draw shows the rule's sentence. Both places show each origin's
  progress and **Close task**, which asks first. Progress that left decision reviews
  unread because an access check could not be made now says how many, to read the task
  again after the source syncs.
- **Review sampled decisions.** In Sample mode a writer takes sampled decisions with
  **Take 5 decisions**. A meeting or chat decision opens the tab's own decision row with
  its review actions; a decision the queue does not list (an email, issue or document
  decision, or one that no longer waits) opens in the memory drawer, which offers the
  same review actions. Each reads **Reviewed** once a person's review stands on it; one
  not reviewed yet goes back with **Give back**.
- **Label documents.** In Decision labelling a writer takes whole sets with **Take sets**
  and opens a document of a set with **Label**. The form shows the document's turns, or
  its paragraphs when it has none, and never a mined decision. Text the original hid shows
  dimmed under a line that says so, and struck through where agents do not read it, as on
  the Documents page. A document without turns shows the text a read serves, without the
  passages agents do not read, since a label of it counts characters of that text. Each
  decision is a row.
  **Supports**, **Decided by this speaker** and **Owner is this speaker** act with a
  whole turn. **Mark text** opens a turn's text, where a selection made with the keyboard
  or a pointer is taken by **Add as support**, **Set as decision maker** and **Set as
  owner**. **Same decision as…** opens another document of the set, whose **Same decision
  here** points to it. **Save** sends the label with the revision of the text each of
  its marks was made in, and stays available until the other labeller's label of the
  document is in. The third holder of a set whose two labels of an item disagree sees
  both and sends the final list with **Adjudicate**. **Give back** returns the whole set
  after asking.
- **Refusals keep the draft.** A problem with one decision, such as a pointer to a
  document that changed after it was labelled, shows on its row, and a decision with no
  place it is stated is caught before it is sent. A label saved in another tab or window
  offers **Reload**, which shows the saved label and lets the next **Save** replace it. A
  document that changed since it was read offers **Read it again**, and a mark made
  before its document changed shows on its row, without the words it covered, and keeps
  **Save** unavailable until it is removed and its passage marked again; a document that
  changed after it was labelled, a label the other labeller's label overtook, or a closed
  task turns **Save** unavailable with the reason. A failed read of the sample keeps the
  sets and the open form on screen, with **Retry**. Leaving the page, opening another
  document or switching tabs with unsaved edits asks first.
- **Report.** In Decision labelling an admin computes a report with **Report**: a table
  per origin, each figure as its value and interval with its state, the per-source
  table, and the origins Loom's public stratum passed. A value and an interval's low end
  are rounded down to a whole percent and a high end up, so a figure below the gate never
  prints on it. The stored latest report shows with when it was computed. A report that
  added items and decisions not every admin reads, the per-item ones the admin's access
  list admits and those that carry a label the admin's label admits, says how many, and
  that the stored report leaves them out, and one that left items out because a copy's
  access could not be checked now says how many, to run the report again after the
  source syncs. For the namespace's admins, the **Decision quality** card under
  **This namespace's memory** on the Health page shows the stored report's decision
  precision and recall per origin, which count no per-item item or decision and none
  that carries a label, and never computes one.

A writer reaches Decision labelling from **Decision labelling** in a shared collection's
menu on the Documents page, and from Sample mode's **Label documents**. Decision
labelling's **Review sampled decisions** opens Sample mode. Each of these links keeps
the collection. The dashboard holds no role on a collection, so on one the server
decides: a refused `get` leaves the writer's part, with the admin controls unavailable.

## Expiry, erasure and privacy removal

A task's rows expire 180 days after its draw. An erasure of a user removes the tasks they
drew, their claims, labels and adjudications, and the reports they computed: the sets they
held return to the pool. An erasure of the namespace removes its tasks, and one of a
mirror it reads through removes the items drawn from the mirror, with their labels. A
privacy removal of a document deletes the rows pinned to its address, its claims and
labels among them, and a partial removal deletes the rows pinned to a removed revision
only. A claim row names the revision its item was pinned at when the claim was written,
after the claim pinned a moved item again, and keeps it when a later read pins the item
again: a partial removal of that revision takes the claim, and its holder keeps the set
by their claims on its other items, or holds it no more and may claim it again. The
erasure census counts the rows before and after.

`draw`, `report`, `close` and every labelling action answer 503 `rollout_incomplete` until
every live server runs the migration that adds the table: an older server's erasure and
privacy removal would miss it. `decision_sample`'s `get` answers throughout.

## Where to use it

- `knowledge.suites.decision_sample`
  ([reference](../../reference/operations/knowledge.md#knowledgesuitesdecision_sample)):
  the dashboard's Decision labelling tab draws, reports on and closes a task, Sample mode
  draws and closes one, and the Health page's Decision quality card reads its stored
  report ([in the dashboard](#in-the-dashboard)); over HTTP, an SDK,
  `loom suites decisions sample` and `loom suites decisions report`
  ([from a terminal](#from-a-terminal)), or `loom call knowledge.suites.decision_sample`
  with the namespace and the action (`draw`, `get`, `report` or `close`). It is not
  offered over MCP.
- `knowledge.suites.decision_label`
  ([reference](../../reference/operations/knowledge.md#knowledgesuitesdecision_label)):
  the dashboard's Decision labelling tab and Sample mode, under the labeller's own sign-in;
  over HTTP, an SDK, `loom suites decisions label`, or
  `loom call knowledge.suites.decision_label` with the namespace and the action, under
  the labeller's own credential. It is not offered over MCP.
