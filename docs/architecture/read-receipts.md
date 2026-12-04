# Read receipts

A read receipt records which revision of an item a read's answer carried: the memory
row's version and content hash, or the document's revision, with the request, the run and
the reader. It answers "which revision of this did that run see" after the item has
changed, which a record of keys alone cannot: once a second revision of a key is written,
a run that read the first looks the same as one that read the second.

A receipt holds identifiers and a hash. It never holds content, a prompt or query text.
Every caller of a receipted op leaves one: an agent, an evaluation, a person in the
dashboard. It records that the server built the answer, not that the client received it.

```mermaid
flowchart LR
    R["the read's legs<br/>(hold the rows)"] -->|"note the revision held"| N["notes of the request"]
    A["the op's answer"] -->|"its items"| W["the op's wrapper"]
    N --> W
    W -->|"after the answer"| Q["queue of the process"]
    Q -->|"one sender, one insert each half second"| T["loom.read_receipts"]
```

## What gets a receipt

Two things meet when a receipted op returns (`records_receipts` in
`server/memory/app/read_receipts.py`, applied where the op is declared):

- **A note.** The code that holds a row while the op runs notes the revision it holds
  (`note_row`, `note_selected`, `note_memory`, `note_document`). Nothing is read again to
  fill a revision in, so a receipt never names a revision written after the read.
- **An item.** The op's answer names the items it carries. A hit the op trimmed, a row
  past a section budget and a candidate that did not rank are not items.

| Op                                                  | Items of the answer                        | Where the revision is noted                   |
| --------------------------------------------------- | ------------------------------------------ | --------------------------------------------- |
| `memory.search`, `memory.ask`                       | the hits returned                          | the fact leg, the term leg, a whole-body read |
| `memory.brief`                                      | the hits its evidence is made from         | the same search                               |
| `search.query`                                      | the memory hits and document hits it keeps | the memory search; the document search        |
| `memory.get`, `memory.get_by_id`, `memory.bulk_get` | the rows served                            | the handler                                   |
| `context.pack`                                      | the stored rows its text prints            | its searches, its pinned and recent row reads |
| `memory.stack`                                      | its pinned, recent and procedure entries   | its row reads                                 |
| `memory.for_file`                                   | the rows its block prints                  | its row read                                  |
| `procedure.match`                                   | the procedures matched                     | its row read                                  |
| `knowledge.search`                                  | the chunks returned                        | where the search builds its hits              |
| `knowledge.get`                                     | the document                               | the handler, for an ordinary document         |

The op the caller invoked writes the receipts. A handler another op runs (the search
inside `memory.ask`, the stack inside `context.pack`) notes into the outer op's notes and
writes nothing itself, so one answer has one set of receipts.

An answer that names a row and leaves its value out (`fields` on `memory.get`,
`omit_high_value` on `memory.get_by_id`) still gets the row's receipt: the read held
that revision.

### Which revision an item takes

Notes are kept per item and version, because one key can hold a row for each writer and
session, and one op can read a row through more than one table.

- **An item that carries its version records that version**: a search hit, a served row,
  a document hit's revision. The note of that version adds the hash, or a document's
  stored version. With no such note the version is recorded alone.
- **An item named without a version takes what the notes of its key agree on**: a row of
  a context pack, a stack entry, a matched procedure, a row a file block prints.
  - One row noted: that row's version and hash.
  - Several versions noted with one content hash: the hash, with version 0. This is one
    revision read through the row and through its search document, which sit at
    different versions (see [the version and the hash](#the-version-and-the-hash)).
  - Anything else, such as two writers' rows under one key: not recorded (version 0, no
    hash).
  - No note under the key: no receipt.
- **A chunk hit of `memory.search`** is filed under its parent row's key. The read held a
  passage, not the row, so its receipt has version 0 and no hash, and it is left out when
  the answer also carries the row itself.
- **A hit whose text another stored row gave** records that row's revision: a hit
  expanded to its whole body (`bodies`) records the body row read for it, and a governed
  definition records the namespace's shared copy that the term leg served, never another
  row under the same key.

### The version and the hash

The hash identifies the content. Two receipts with the same non-empty hash name one
revision of the content, whichever op and table read it. It is the row's content hash as
stored (`row_content_sha256` in `server/memory/domain/trust.py`), the hash an attestation
binds to. A shared copy stores no hash, so a governed definition's receipt carries the
hash of the copy's stored text, which equals its source row's unless the value is one of
those listed below.

The version names the stored row the read held. Which table that is depends on the read:

| The read                                                             | `version` is                      |
| -------------------------------------------------------------------- | --------------------------------- |
| A key lookup, a pinned or recent row, a whole body                   | the `loom.memory` row's           |
| A search hit                                                         | the row's search document's       |
| A shared-scope hit, a governed definition (`kind` is still `memory`) | the shared copy's (`loom.shared`) |
| An item named without a version                                      | the one row noted, else 0         |

A search document is written at its row's version. A later write that copies the row and
leaves its content alone (a change of expiry, a verification, tags, extracted entities, a
re-embedding) moves the row and its search document to different versions, and the
version history (`loom.memory_versions`) holds only the row's. So:

- match two receipts on the hash where both have one;
- use the version to tell reads of one stored row apart, or to fetch the row from the
  table the read used;
- match a hash a client holds from `memory.get` by version against that op's receipt.
  `memory.get` computes its hash from the decoded value, which differs from the stored
  one for a value whose stored form differs from the written one: an object with a null
  member or an empty nested object, a float with no fraction, a dotted key, an ISO
  timestamp string.

The hash is left empty, and the version still recorded, for:

- a high-sensitivity row: the hash of a short secret names it as well as the value does;
- a redacted row: its stored hash is the removed text's;
- a search hit ranked by a leg that reads no hash (the main fact leg and the
  `anchor_first` and `recent_first` tiers read it; the other legs record the version
  only);
- a hit of a later page of a paged search: the page was kept with each hit's version and
  without its hash;
- a row whose stored hash is unset and whose value the read did not hold whole.

### Documents

A document receipt names the source URI, the revision and the chunk, with the stored
version of that revision (`doc_version`): two writes that race can number one revision,
and the stored version tells them apart. When one answer holds two stored versions of one
revision, `doc_version` is 0: not recorded. A document receipt has no hash.

## What gets none

- **A request that runs a mirror leg**, for any item of its answer, a memory row or an
  ordinary document included
  ([access follows the source](document-sources.md#the-mirror): a marked request writes
  nothing that could depend on what a mirror holds). With auth on, that is every request
  of `knowledge.search`, `knowledge.get`, `search.query`, `memory.ask` (which reads
  documents unless told not to), and `context.pack` and `memory.stack` with
  `include_knowledge`, while a namespace in the request's scope has an active mirrored
  source. The notes of code running under private work are dropped
  (`public_diagnostics()`), and a row under a mirror's or a code store's name is left
  out before the rows are queued. The table refuses such a row too
  (`ordinary_namespaces_only`), and with it every row of the insert it arrived in, so
  the check before the queue is the one that decides. A source copy served by `knowledge.get` is never noted.
- **Document passages inside `memory.ask`, `context.pack` and `memory.stack` answers.**
  The memory rows of the same answer get their receipts; the passages get none.
  `knowledge.search`, `knowledge.get` and `search.query` receipt documents.
- **A `memory.get` of a `chunk:` key**, which serves a passage and its neighbours.
- **Reads that list or inspect rather than recall**: `memory.list`, `memory.keys`,
  `memory.inspect`, exports, version history, `memory.related`, `memory.recall`,
  `memory.timeline`, `facts.*`, `memory.record.query`, `procedure.list`,
  `knowledge.synthesize`, `knowledge.query`, and code answers that print memories.
- **A read made while receipts are not written**: `read_receipts_enabled` is off, a
  replica older than the table's migration serves (see
  [rolling upgrades](#rolling-upgrades)), the process's queue is full, or the insert
  failed.

A missing receipt means "not recorded". It is never an error for the read, and a reader
of the table must not take it to mean the item was not served.

## The stored row

`loom.read_receipts` is a plain MergeTree sorted by `(org, namespace, kind, item_key,
ts)`, so an item's reads are one range of the primary key, filtered by revision inside
it. A bloom filter on `run_id` serves "what did this run read". A row is filed under the
namespace that holds the item, so one read over several namespaces writes under each.

| Column                              | Meaning                                                                                           |
| ----------------------------------- | ------------------------------------------------------------------------------------------------- |
| `ts`                                | When the receipt was built, to the second.                                                        |
| `org`, `namespace`                  | The namespace that holds the item.                                                                |
| `kind`, `item_key`                  | `memory` and the memory key, or `document` and the source URI.                                    |
| `version`                           | Memory: the version of the stored row the read held. Document: its revision. 0: not recorded.     |
| `content_sha256`                    | Memory: the stored content hash. Empty: not recorded.                                             |
| `doc_version`, `chunk_idx`          | Document: the stored version of the revision (0: not recorded), and the chunk; `-1` is the whole. |
| `operation`, `request_id`, `run_id` | The op the caller invoked, its request, and the run the request is filed under (`-`: none).       |
| `actor`, `token_id`                 | The token's subject and id.                                                                       |
| `agent`, `user_id`, `session_id`    | The identity the read ran as: the input's, else the token's read scope, else the request's.       |

The reader comes from the request: `actor` and `token_id` from the token, `agent` as the
served-reads log names it (`reader` in `server/memory/app/served_reads.py`). A document
op's input names no agent, user or session, so its receipt takes the ones the request
named to the transport. A read that names no user has `user_id` `-`: the token's subject
is in `actor`, so reads made as an end user stay apart from reads a token of the same
name made. Over MCP, a document read that names no session carries the id of its
connection, which groups one client's reads.

The run is the one every ledger files the request under (`ledger_run_for` in
`server/observability/run_context.py`): the request's own `run_id` when it carries one,
else the run bound to the request (the `X-Loom-Run-Id` header, or an MCP session's run).
A receipt, the op ledger row and the exposure row of one request therefore name one run.
A read's `run_id` also filters the rows it reads, so a read that filters on another run's
rows is filed under that run.

Over MCP the bound run is the session's, for every receipted op, the ones whose input
takes no `run_id` included (`_LABELLED_READS` in `server/transport/mcp_runs.py`). A run
opened there with `run.begin` has an id of its own that no read carries, so its row
names the session's run in `metadata.session_run` (`_begin_metadata` in
`server/tasks/app/run.py`), and its reads are the session's receipts made while it was
open. The label is set when the request runs: a receipt filed without it joins no run
later.

**Lifetime.** A receipt is a trace, not memory. Rows expire 180 days after `ts`; whole
monthly parts are dropped, so a row can outlive that by the rest of its month.

## Reading the table

No op serves this table; it is read with SQL. Bound every read by time: an item that is
read often has many rows, and a run's rows sit in every namespace it read.

Which revision of an item a run saw:

```sql
SELECT ts, operation, version, content_sha256
FROM loom.read_receipts
WHERE org = {org:String} AND namespace = {namespace:String}
  AND kind = 'memory' AND item_key = {key:String}
  AND run_id = {run:String} AND ts >= {since:DateTime}
ORDER BY ts
```

Which runs were served a revision, by its hash:

```sql
SELECT run_id, min(ts) AS first_read, uniqExact(request_id) AS requests
FROM loom.read_receipts
WHERE org = {org:String} AND namespace = {namespace:String}
  AND kind = 'memory' AND item_key = {key:String}
  AND content_sha256 = {sha256:String} AND ts >= {since:DateTime}
  AND run_id != '-'
GROUP BY run_id
ORDER BY first_read
```

What a run read:

```sql
SELECT namespace, kind, item_key, version, content_sha256, min(ts) AS first_read
FROM loom.read_receipts
WHERE org = {org:String} AND run_id = {run:String}
  AND ts >= {since:DateTime} AND ts < {until:DateTime}
GROUP BY namespace, kind, item_key, version, content_sha256
ORDER BY first_read
```

What a run opened over MCP read: its session's receipts from its start to its close.
`ts` is a whole second, so the window starts at the second the run opened in.

```sql
WITH run AS (
    SELECT JSONExtractString(metadata, 'session_run') AS session_run,
           toStartOfSecond(started_at) AS opened,
           ifNull(completed_at, now64(3)) AS closed
    FROM loom.agent_runs FINAL
    WHERE org = {org:String} AND namespace = {namespace:String} AND run_id = {run:String}
)
SELECT namespace, kind, item_key, version, content_sha256, min(ts) AS first_read
FROM loom.read_receipts
WHERE org = {org:String} AND run_id = (SELECT session_run FROM run)
  AND ts >= (SELECT opened FROM run) AND ts <= (SELECT closed FROM run)
GROUP BY namespace, kind, item_key, version, content_sha256
ORDER BY first_read
```

The statement returns nothing for a run whose row names no `session_run`. A run opened
over HTTP has its reads under its own id.

- **Count revisions, not rows.** `request_id` is the caller's when the caller sends one,
  so it is not unique, and a request sent again writes its rows again. Group by
  `(run_id, kind, namespace, item_key, version, content_sha256)`.
- **Never ask for `run_id = '-'` alone.** It is every read made outside a run. A read by
  run prunes by month and org and then tests the bloom filter on what is left.
- **The query behind a read** is not in a receipt. The exposure row of the same
  `request_id` in `loom.memory_exposures` carries the query's digest and the keys
  returned.

## Cost

- **On the request's path**, a note is a dictionary write, and the main fact leg selects
  one more column, `content_sha256`, from the search rows it already reads. No read is
  added. While receipts are not written, nothing is noted either.
- **After the answer**, the op queues its rows. One sender per process waits half a
  second and sends what has queued in one insert (a waited async insert,
  [batched inserts](clickhouse.md#batched-inserts)). Receipts therefore hold one pooled
  connection and send at most two inserts a second whatever the read rate; the batch
  grows with the rate instead. A receipt can be read about a second after its answer.
- **CPU.** An insert costs the process about two milliseconds whatever it carries, which
  is why the answers of half a second share one. Measured in one process against a local
  ClickHouse with two items an answer, receipts cost 0.5 ms of process CPU a read at 18
  reads a second and 0.2 ms at 200 reads a second.
- **A slow or failing store loses receipts, not reads.** The queue holds at most 10,000
  rows; past that an answer's rows are dropped. The client sends an insert again once
  when its connection drops; an insert that fails after that, or times out, loses its
  batch, which is not queued again: a store that is down gets no backlog, and a batch
  that landed late is not written twice. Each loss is counted and logged at the first,
  the tenth, the hundredth occurrence and so on.
- **Storage** is about 40 to 60 bytes a row after merges with the server's default
  compression, up to about 90 where every part is LZ4-compressed. Rows a day are the
  receipted reads a day times the items an answer carries: 100 reads a second with 5
  items each write 43 million rows a day and hold about 7.8 billion rows, 310 GB at 40
  bytes a row, over the 180 days.

| Setting                 | Default | Effect                                                                                                                                                     |
| ----------------------- | ------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `read_receipts_enabled` | on      | Off stops new rows: at once in the process that took the change, within one refresh of the overrides in the others. Stored rows expire by the table's TTL. |

## Checking that receipts are written

```sql
SELECT operation, count() AS receipts, max(ts) AS latest
FROM loom.read_receipts
WHERE org = {org:String} AND ts >= now() - INTERVAL 10 MINUTE
GROUP BY operation
```

When reads answer and this returns nothing, the server log says why:

| Log line                                                        | Meaning                                                             |
| --------------------------------------------------------------- | ------------------------------------------------------------------- |
| `read receipts are not written while a live replica is below …` | An older replica still serves, or no replica heartbeat was read.    |
| `read receipts dropped past the queue bound`                    | The store is slower than the reads; the line carries the rows lost. |
| `read-receipt write failed`                                     | An insert failed; the line carries the count and the error.         |

No line and no rows: `read_receipts_enabled` is off, or the requests run a mirror leg.

## Erasure

`loom.read_receipts` has a namespace step and a user step, both `read_receipts.delete`,
and a census row in each scope.

```mermaid
flowchart LR
    A["erasure recorded"] --> B["step: delete every<br/>receipt of the reader"]
    B --> C["census: count the reader's receipts<br/>stamped before the erasure was recorded"]
    R["the user's later reads"] -.->|"new receipts,<br/>not counted"| C
```

- A namespace erasure deletes the receipts filed under the namespace: the receipts of
  its items, whoever read them. Receipts of reads its agents made of other namespaces'
  items are filed under those namespaces and stay.
- A user erasure deletes the receipts of reads the user made: as the end user the read
  ran as (`user_id`), or as the token's subject (`actor`), under any spelling the
  directory ties to the user, all compared lower-cased (`RECEIPT_READER` in
  `server/erasure/store/predicates.py`). It fails closed when the directory cannot be
  read.
- The user step deletes every receipt of the reader it finds. The census counts the
  reader's receipts stamped before the second the erasure was recorded in
  (`RECEIPT_READER_BEFORE`, `recorded_scope` in `server/erasure/store/mutations.py`). A
  user who keeps reading after asking to be erased writes new receipts; those are later
  activity, not what the erasure was asked to delete, so they do not fail it. They
  expire with the table, or leave with the user's next erasure.
- A receipt of another reader that names a row the user wrote keeps the key, version and
  hash until the table's TTL, as the exposure ledger keeps the key. The hash still
  matches the erased text, so someone who reads the table and guesses the text can
  confirm the guess. The hash of a high-sensitivity row is never stored.
- Both steps delete with a lightweight `DELETE FROM` in every mode
  (`LIGHTWEIGHT_PURGE_TABLES` in `server/erasure/store/mutations.py`). A namespace's or a
  reader's rows sit in every monthly part, so an `ALTER TABLE … DELETE` would rewrite the
  whole table for one erasure. The rows leave every read at once; their bytes leave at
  the part's next merge, when the reclaim worker applies the mask, or with the part.

A receipt is written after the answer. One built by a read that was in flight when an
erasure finished can land after the erasure's census; it holds identifiers and a hash,
and expires with the table. A receipt stamped before a user's erasure was recorded that
lands between the step and the census (its process had not sent it yet, or the store
was slow) is counted: the erasure fails with `loom.read_receipts` in its `residue` and
completes when run again.

## Rolling upgrades

An older build's erasure saga has no step for `loom.read_receipts`, so the table gains no
row while such a replica serves: a receipt is written only when every live replica's
schema is at the table's migration or later (`every_live_replica_at` in
`server/core/instances.py`), and none when no heartbeat can be read. The process logs
once that it is not writing.

Before a rollback to an older build, the operator turns `read_receipts_enabled` off and
runs `TRUNCATE TABLE loom.read_receipts`, and runs it once more after the first older
replica serves, for what this build wrote in between
([upgrades](../operations/upgrades.md#rollback)).

## Invariants

- A receipt's revision is one a read of that request held. It is never looked up
  afterwards and never inferred from the item's latest value or from another row under
  the same key.
- A receipt holds no content, no prompt and no query text.
- A request that runs a mirror leg writes no receipt.
- Over MCP every receipted op is labelled with the session's run: an op whose input takes
  no `run_id` is in `_LABELLED_READS`.
- A receipt never fails the read it describes, and receipts hold one connection of the
  process and send at most two inserts a second, so they do not take connections from
  reads.

## Source entry points

- `server/memory/app/read_receipts.py` (`records_receipts`, the `note_*` helpers, the
  per-op item extractors, the sender)
- `server/memory/domain/read_receipts.py` (`Item`, `Noted`, `revision_of`, `receipts`)
- `server/memory/store/read_receipts.py`
- `server/knowledge/app/read_receipts.py` (the document ops' wrapped handlers)
- `server/transport/mcp_runs.py` (`_LABELLED_READS`, `session_label`) and
  `server/tasks/domain/run_metadata.py` (`session_run_of`): the run an MCP read is filed
  under

## Related

- [Memory architecture: erasure saga](memory-architecture.md#erasure-saga)
- [Rolling upgrades](rolling-upgrades.md)
- [Storage layout](storage-layout.md)
- [Runs](../features/runs.md)
