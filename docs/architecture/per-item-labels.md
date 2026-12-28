# Per-item labels

A mirrored copy is read through its own access list, so a row written from what a copy
said can tell a reader of its namespace what that reader may not open. A per-item label
carries the copies a row was drawn from, and Loom serves the row only to the readers every
copy's current list admits. This page states the design, what it covers and the
alternatives not taken; [labels](labels.md) holds the mechanism.

## The design

- **The label.** A row's label carries per-item entries beside its namespace entries:
  each copy it was drawn from, named by its mirror and source URI, stored once per
  distinct set. A read admits the row only when the request's check admits every item,
  the check a fetch of the copy runs: the copy is still served, its source's listing is
  current and its list admits the reader. A check that fails admits nothing
  ([per-item entries](labels.md#per-item-entries)).
- **Attribution.** Every read that serves a copy, or a row carrying items, records the
  items under the reader's run, the MCP session's run and the reader's writer identity
  (the sign-in session, the bot or the token). A write reads those records, the writer
  identity's within `labels_token_run_window_s`, and carries the items they hold. A read
  whose record cannot be written, and whose marker of the missing record fails too, is
  refused, since a later write could carry what it read
  ([per-item reads and attribution](labels.md#per-item-reads-and-attribution)).
- **Outcomes.** The first rule that holds settles an attributed write: past
  `kept_label_max_items` items it is refused; a `kept` request from a write with a person
  is kept; past `write_label_max_items` items it is kept, or withheld for a writer with no
  person; a write with no person is labelled; a revision of its person's own kept row that
  does not ask for `labelled` is kept; a `labelled` request, a write into a target that
  labels people's writes, and a write every person who reads the target may open through
  every item's list are labelled; any other is kept for its person and served to that
  person alone. The answer says how each row was stored ([outcomes](labels.md#outcomes)).
- **Reads.** Each content op is in one of four classes, which decide the items and rows
  a call resolves to when it does not ask: every item and row the caller's check admits
  for a read by key, address or question, no item and the caller's own rows for a bulk
  read, neither for a recall read, and neither for a rendered block whatever it asks
  ([which reads serve per-item content](access-lists.md#which-reads-serve-per-item-content)).
  A call at `false` serves no row carrying items, its writer's included. A call at
  `"own"`, and a bulk read that does not send the field, checks the sets that hold the
  caller's rows and serves the caller's own rows of those its check admits, and no other
  writer's; `memory.list` counts the rows it leaves out that the caller's check admits.
  The profile render and a namespace snapshot check items under a scope of their own and
  serve such rows as the call's rows say. `erasure.export` of a `user_id` scope reads no
  shadow, and of a `speaker` scope serves the per-item rows of `derived_rows`,
  `decisions` and `added_rows` only when its rows are `admitted`.
- **Surfaces with no reader to check.** A surface whose output reaches readers Loom cannot
  check one by one serves no row carrying items: the SQL views and memory webhooks by the
  row's shadow namespace, the pull request block and the instructions plan by their
  ceiling, `loom instance export` by leaving such rows behind, `loom export` by sending
  `include_per_item: false` on every read, and the entity export because the entity graph
  takes no labelled row. A namespace snapshot is a file in its caller's hands: it holds
  the per-item rows the call's rows serve, by default the caller's own, each with its
  items.
- **Disclosure.** `governance.declassify` never selects a row whose label carries items: a
  narrowed label holds entries alone and would serve the row to readers its items refuse
  ([declassify](labels.md#declassify)). Such a row reaches readers its items' lists leave
  out only through a disclosure: a person's decision in the dashboard, after a preview, by
  someone on every item's list who holds the declassify role on each item's collection,
  which a source can turn off ([disclosure](labels.md#disclosure)).
- **Writes that carry no label.** A decision is stored in the namespace itself, served to
  every reader and rendered into pull requests, and its review records are served to the
  namespace's writers, so `decision.record`, `decision.outcome` and a `decision.review`
  that writes the caller's text (a correction, a note, a reject's reason) refuse text the
  writer's per-item reads attribute and write nothing; `memory.set` saves the same text
  kept or labelled. A user correction offer is served to its author alone, from sessions
  they took part in, at every `include_per_item` value ([decisions and user
  corrections](labels.md#decisions-and-user-corrections)).

## What it covers

The guarantee holds for what Loom can attribute. Content carried where it cannot, such as
what a person retypes, a write through another credential or a write from another run or
session after the window, is outside it by design, and the read audit records who read
which item. A holder of the store credentials reads beneath every check, and an earlier
release's `loom export`, which sends no `include_per_item`, carries the per-item rows its
own principal wrote. The [security page](security.md#what-per-item-protection-covers)
states each case.

## Rejected alternatives

- **Namespace-only labels.** Labelling a row with the mirror's namespace would admit every
  reader of the mirror, though each copy in it has its own list, or refuse each of them.
  A mirror's namespace never joins a label, and a label that names one is refused.
- **Refusing every write after a mirror read.** A session that read one copy could save
  nothing, the parts unrelated to the copy included, and a client would route its saves
  through another credential, which Loom cannot attribute. Labelling keeps the write and
  narrows who reads it, and a kept row stays its writer's.
- **The list copied into the row at write time.** The row would keep serving readers a
  share later removed. The check reads each item's list at every read, so a row follows
  its copies' lists as they change.
- **Matching a write's text against the copies.** A paraphrase would pass and unrelated
  text that shares words would not, and every write would read the copies' text. The
  records of what the writer read are the evidence a label is built from.

## Invariants

- A row whose label carries items is served only to a request every item's current list
  admits; a check that fails or cannot be verified admits nothing.
- A surface that cannot run the check for each of its readers serves no such row.
- A write of decision text, which cannot carry a label (`decision.record`,
  `decision.outcome`, a `decision.review` correction, note or reject reason), is refused
  when per-item reads attribute it.
- `governance.declassify` never narrows a label that carries items; only a disclosure a
  person on every item's list confirms publishes such a row past those lists.
- A count of left-out rows reaches an answer only from rows the caller's own check admits,
  and names no item.

## Source entry points

- `server/core/label_scope.py` (`ItemRef`, `item_set_id`, `per_item_ceiling`)
- `server/core/per_item_scope.py`: how a call resolves which items and rows it serves
- `server/auth/namespace_labels.py` (`item_sets`, `items_admitted`)
- `server/knowledge/app/item_check.py`: the check of each item's list
- `server/core/request_work.py` (`note_served_item`), `server/memory/app/run_reads.py`
  (`writer_key`): the record of item reads
- `server/memory/domain/labels.py` (`decide`), `server/memory/app/labels.py`
  (`resolve_outcome`, `refuse_drawn_from_items`): a write's outcome
- `server/memory/app/declassify.py` (`_carries_items`)
- `server/memory/app/disclosure.py` (`may_disclose`)
- `server/memory/app/graph_holders.py` (`derives_graph`)
- `server/cli/okf.py` (`_EXPORT_READ`)

## Related

- [Labels](labels.md)
- [Access lists on worker uploads](access-lists.md)
- [Security](security.md)
- [Read receipts](read-receipts.md)
- [Copying a namespace to another Loom](../operations/okf-sync.md)
