# Content writers

Under the Postgres authority, every change to a content namespace's documents on its
[content shards](content-shards.md) is made by one writer per writer bucket: a write, a
deletion, a restore, a take-back, a metadata change or an erasure step. The writer is the
process that holds the bucket's lease. It checks each change against the heads it was built
on, logs the batch on the cell's ClickHouse service, inserts the batch's rows and then its
heads, the commit point, and confirms that it still held the lease. ClickHouse-only and
Loom Lite run none of this: they keep the cell's own write paths, with no new statement,
wait or lock.

The code is `server/knowledge/app/content_writer.py` (leases, batches, forwarding),
`server/knowledge/app/writer_listener.py` (the listener),
`server/knowledge/app/writer_client.py` (its requests),
`server/knowledge/domain/content_batch.py` (the pure checks, rows and order),
`server/knowledge/store/shard_writes.py` (the shard statements) and
`server/knowledge/store/batch_logs.py` (the batch log). The writer's clocks are
`loom.knowledge.content_writer.sync_write_seconds` and
`loom.knowledge.content_writer.vector_lag_seconds`
([telemetry](../features/observability/telemetry.md)).

## Where writers run

Every web process under the Postgres authority with `content_writer_port` set can hold
writer leases. A change for a bucket this process does not hold goes to the holder over the
writer listener ([forwarding](#forwarding)); with no live holder, the process takes the
lease itself (`content_writer.submit`). A process without a listener holds no lease: with
no live holder its changes answer `writer_starting`. A synchronous write and an erasure
step are each a batch of their own, at once, ahead of the queued changes; any other change
waits for the bucket's next batch, `content_writer_batch_seconds` after the first change
queued since the last one. A change queued while a batch runs waits for the batch after it,
`content_writer_batch_seconds` after that one, with no later change needed to start it.

A call that writes documents of several buckets, or inserts vectors of several, starts the
writer of each bucket this process runs before any bucket writes, so a `writer_starting` from
one of them means nothing was written. A bucket forwarded to its holder answers only when the
holder runs it, so once another bucket wrote, its `writer_starting`, like any bucket's error,
answers `outcome_unknown`. Every insert and every read a batch decides by goes to the shard's
database on its warehouse's writer service
([warehouse services](content-directory.md#warehouse-services)).

## Leases

A bucket's lease is a row of `loom.leases`, `content-writer:<org_id>:<ns_id>:<bucket>`,
with a fencing token and a nonce as every row lease has
([storage layout](storage-layout.md#leases)), and the holder's pod address on the writer
listener (`pod_address`, null for every other lease). The
[content directory](content-directory.md#placement-at-creation) inserts every bucket's row
released when it places the namespace: an empty holder, no address, an expiry already
past.

- **Take.** A take reads the row (`WRITER_STATE`) and replaces it only while it is expired
  or released (`WRITER_TAKEOVER`), or inserts a missing one (`WRITER_INSERT`). A take
  statement that fails may have committed, as when its answer is lost in a Postgres
  failover: when the row it read was missing or released, nothing ran under it, and the take
  releases it by the lease's nonce; a row it took from a holder that stopped unheard is left
  to expire, which keeps the next take's wait. The take then raises the error. Before its
  first insert it waits the lease's TTL plus the send bound (`rmt_carry.send_bound_s`:
  the transit allowance, the write limit and a margin), past any insert a holder that
  stopped unheard could still have running. A released row under
  `LOOM_PG_DURABILITY=synchronous` needs no wait, since no failover loses the release;
  under `local` durability it waits too. A synchronous write that would wait more than
  `content_writer_start_wait_seconds` answers 503 `BACKEND_UNAVAILABLE`
  (`reason: "writer_starting"`) with the wait as `retry_after_s`, having written nothing.
  The bucket then starts: its epoch, the close of what the holders before it left open
  ([epochs](#epochs)) and its holds read. A start that fails answers as a batch that fails
  before its log ([the batch](#the-batch)), and the next write starts the bucket again.
  A take reads the namespace's directory row from Postgres (`read_for_write`), so a
  `dropping` namespace refuses with `ERASURE_RUNNING`. A process runs one take of a bucket
  at a time, which every write of the bucket waits for; writes of other buckets do not. A
  live row under the process's own holder, of a bucket it no longer runs, answers
  `writer_starting`, and the write is never forwarded to the process's own address, which
  would refuse it. While the process is still releasing the bucket the retry comes in a
  sixth of the TTL. When the bucket was let go with its row left unrenewed, as a placement
  refusal does, the retry comes when the row expires, and the next take of the expired row
  waits the full wait.
- **Renewal.** One statement a tick renews every writer lease a process holds
  (`WRITER_RENEW`, over arrays of names and nonces), a tick being a sixth of
  `content_writer_lease_ttl_seconds`. A lease missing from its answer was taken over and is
  dropped. A lease taken while the statement runs is not in it, and the next tick judges it.
  A holder whose last renewal landed more than half the TTL ago refuses its batches with
  `writer_starting` and keeps the lease, whose next renewal by its nonce either lands or
  finds it taken over.
- **Release.** A holder that ran no batch under a lease for
  `content_writer_idle_release_seconds` releases it, unless a training check is due or runs
  under it; a lease of an org a move between cells fences goes once its queue is empty, a
  training check stopped ([moving an org](cells.md#content-shards)); and a process releases
  every lease at shutdown, all at once, within 10 seconds: no batch starts, a training
  stops, the running batch ends, every unanswered send ends, a batch that did not land is
  closed ([epochs](#epochs)), the closing record is written while the lease is held (else
  the next take writes it), and the row goes back to the released form (`WRITER_RELEASE`),
  so the next take under synchronous durability waits for nothing. A lease not released by
  then expires. A release that fails stops the renewals all the same: the row expires, and
  its next take waits the full wait.
- **Handover.** An operation that needs a namespace's writers stopped (a move, a restore, a
  change of bucket count, a namespace erasure, the compaction pass's deletion of an
  unreferenced access group) asks each holder over the listener to hand its lease over
  (`take_for_operation`): the holder stops as at a release and writes the successor's
  holder, nonce and address with a new token (`WRITER_HAND_OVER`). Its answer carries what
  is left of its take's wait, which the operation waits before its first insert: none once
  the holder's bucket started. An org deletion's content key step skips that wait and a
  take's for its own leases, both of which the org's stop wait has outlasted ([deleting an
  org](cells.md#deleting-an-org)), but not for a move's abort. The operation reads the row
  each second and asks each holder the row names once, so a write's take that won the row
  after the operation read it is asked too. A request that arrives while the holder's take
  of the row runs, after the take committed the row and before it made the bucket, waits for
  the take, at most half the TTL, then hands over the bucket the take made. A write that
  waited for the same take writes no batch: the take's end wakes the request first, so the
  write finds the bucket let go and answers `writer_starting`. A request that arrives once
  the bucket is made can find a write's epoch started; it closes it as a release does, and
  the write's batch answers `writer_starting`. A holder that does not answer within the TTL,
  or whose stop fails and answers an error, is waited out, and the operation takes the lease
  once the row expires, with the full wait. While an operation holds the lease, a write
  forwarded to it answers `writer_starting`. An operation that writes rows, a namespace
  erasure under a legal hold, writes a bucket's as one batch under the lease it holds, in an
  epoch it opens as a take does (`write_as_operation`). Its hand-back releases the row. An
  operation cancelled inside its wait stops renewing the lease and lets the row go as a
  failed take does: released when the row it read was missing or released, else left to
  expire, keeping the wait.
- **Sweep.** The leader's lease sweep (`ROW_SWEEP`) leaves rows named `content-writer:*`:
  a released row stays until its namespace's deletion deletes it, so a namespace idle for
  hours still takes its lease with no wait.

## Epochs

Each holder writes under an epoch, a `UInt32` per (namespace, writer bucket): its first
statement reads the highest epoch of every bucket of its namespace on the shard from
`writer_epochs`, in one statement with the bucket's own, and inserts the next. A head row's
`head_version` is the epoch above the batch number within it (`content_batch.head_version`),
so every head a holder writes sorts above every head of the holder before it, and above
every head of a bucket whose documents a [change of bucket count](#a-change-of-bucket-count)
gave it. A holder that would pass the last batch number closes its epoch and starts the
next.

A take reads the bucket's newest batch-log row below its own epoch. When that is a batch
row, a holder stopped without closing it (or died before closing its own predecessor's), and
the new holder writes its closing record: the batch landed when the shard holds a head of
its head version, read under sequential consistency, or when it wrote no head (returned
vectors or carries alone). A batch that did not land gets a `withdrawn` head, at batch 0 of
the new epoch, for each version it created, a (document, content version) its log's heads
name with no row in `heads`; a version that already has one keeps its acknowledged head.
These heads carry the placement guard of every head insert ([the batch](#the-batch), step
5). With no row below its epoch, the bucket's rows left with the table's TTL ([the batch
log](#the-batch-log)), so whether the last batch landed is unknown; the rows of a batch that
did not land then keep no head, and no read serves them unless a write whose clock still
trails their version takes it again ([the batch](#the-batch), step 4), and the masking pass
ends them as a `withdrawn` head would ([the masking
pass](content-shards.md#the-masking-pass)). In both cases the namespace is first marked for
the recount of its term counts, before any `withdrawn` head is written. When the newest row
below its epoch is older than the bucket's newest epoch, or there is none, that epoch holds
no row: the take ends it with a closing row at its batch 0. It writes that row after a batch
row's closing record, so the retry of a take that fails before the record still reads the
batch row as the newest and closes it, or, with no batch to close, before it inserts its own
epoch, so a take that fails reads the same epochs again. A take that fails between its epoch
insert and that row leaves that epoch without one, since its retry ends the failed take's
epoch instead, and a batch row a stalled holder lands there stays unmarked ([the batch
log](#the-batch-log)).

A holder closes a batch of its own whose log was written and whose heads did not land (a row
or head insert that failed, a placement refusal, a cut connection), or whose recount mark
failed, before its next batch or its release, once the batch's sends can no longer run. It
checks the batch as a take does, marks the recount, and then, for one that did not land,
writes the `withdrawn` heads as a batch of their own, logged like any other. Before the
`withdrawn` heads, a close by a holder or by a take codes again the versions the batch left
coded under a group their heads do not name ([code rows](content-shards.md#code-rows)). A
close runs before the log of the batch it precedes, so a close that fails, or whose own
outcome is unknown, answers that batch as a failure before its log ([the
batch](#the-batch)). A `withdrawn` head never names an acknowledged state: the choice of a
document's head and the hold check skip it, so the head stays the acknowledged one, and only
an erasure step acts on a withdrawn version, which stays `withdrawn`.

A take-back writes a state of its own, `taken_back`, a change its writer made, unlike
`withdrawn`: its document then has no head, and the version the taken-back one superseded
stays superseded. The next write reads no head, so a write built on the superseded version
is refused `HeadMoved`. A take-back acts only on the head it read, as every head change but
an erasure step does ([the batch](#the-batch), step 1). As for a withdrawn version, only an
erasure step acts on a taken-back one, whose rows stay on the shard; `taken_back` is no
erasure evidence.

## The batch

Until its log is written (step 3), a batch has sent none of its entries. A store failure
before then, in the bucket's start or the close of its last batch ([epochs](#epochs)) too,
answers `writer_starting` with the store's own `retry_after_s`, at least 1: a ClickHouse
statement past its deadline, a lost connection, a full pool, a state of ClickHouse's own
that clears, a Postgres outage, or a close whose own outcome is unknown. The next write runs
the batch again. Any other failure raises as it is, since a retry would meet it again: a
refusal, such as new access groups past the bucket's indexes, a stored key that does not
open, or a bug. The writer's own answers pass unchanged too: `writer_starting`, and what a
placement refusal answers once it reads the directory row again (step 5): `namespace_moved`,
`ERASURE_RUNNING`, `namespace_restoring`, or a missing row's internal error, which only a
bug leaves.

1. **Heads.** One statement reads the newest head of every version of the batch's
   documents, and of each document an entry carries columns from (`built_from`), on its
   shard. An entry is refused `DocumentErased` when its own revision or content hash, the
   version it acts on, the version it read or a `built_from` version has an `erased` head;
   `HeadMoved` when the document's head is past the one it read (`over`), or another entry
   of the batch writes the same document first; and `conflict` when its
   `expected_revision` is not the live revision. An erasure step, and a carry, which moves
   no head (step 4), are refused only for a version with no head row, whatever its newest
   head's state, but for a carry of per-document rows: it is refused `DocumentErased` for an
   `erased` version and as for a version with no head for a `withdrawn` or `taken_back`
   one, as the masking pass takes an ended version's rows by the head rows that end it and
   a carry writes none. A turn's sync entries alone are never refused. Every other entry
   that acts on a stored version is refused for one whose newest head is `withdrawn` or
   `taken_back`, as for a version with no head, and refused `HeadMoved` unless the head it
   read is of that version: a row of another version would sort above the head and replace
   it. A document's head is the newest row of its newest version, as readers take it, so an
   erasure step's row of an older version leaves it in place, and a document whose head
   would be `erased` or `taken_back` has none, as no read serves either.
2. **Keys and holds.** One Postgres statement reads the key that seals each write's new
   version, the keys of the stored versions the batch opens and the namespace's active holds
   (`source_keys.batch_keys`; a mirror's are its namespace's, projected to their source
   targets). A new source address's first key is made by one more statement. An entry that
   deletes a held document, or drops a `source:<name>` tag a hold keeps it by, is refused
   423 `LEGAL_HOLD`: a write's head drops every tag it does not name, and a head change
   keeps the stored tags unless it names others. With the holds unreadable, or more active
   than a build takes, every such entry is refused 503 `HOLDS_UNREADABLE`. An entry whose
   key was not read, its source's keys deleted, is refused `DocumentErased` alone: a write's
   sealing key, or the stored version's key a sealed head change or a carry of per-document
   rows seals under. Then an entry that would take its org past its documents limit or its
   byte limits is refused with the unit it passes (`QUOTA_EXCEEDED`, or `RATE_LIMITED` for
   the bytes written in an hour), checked against the org's usage as this process last read
   it plus what its batches committed since, so the check sends no statement
   ([quotas](content-shards.md#quotas)).
3. **Batch log.** The batch's row of `loom.content_batch_logs`, written and acknowledged
   before any shard insert ([the batch log](#the-batch-log)), each attempt only while the
   lease is held. A log that fails stops the batch with an error: while the cell's
   ClickHouse takes no write, writes stop and reads go on.
4. **Rows.** In parallel, every one answered before the heads: the new versions' segments,
   their postings and pairs, `chunk_terms` rows and `term_df` deltas (each version's delta
   under its own deduplication token), the `vectors` rows reused from the document's live
   version by input digest and the `embed_queue` rows of the other chunks, under each model
   the namespace's directory row queues a chunk under (`model_switch.queued_models`), the
   row as this process caches it at the batch, none for a document outside its org's
   embedding cap ([the embedding drain](content-shards.md#the-embedding-drain)); the
   `metering` rows of the namespace's counts of chunks without a vector ([unembedded
   chunks](content-shards.md#unembedded-chunks)), of its live documents and of the text
   bytes the batch writes, under the batch's token ([metering](content-shards.md#metering));
   the live versions' vectors are read at
   once; the `access_groups`, `access_members` and `access_principal_groups` rows of every
   group the batch names ([bitmaps](content-shards.md#bitmaps)); a `vector_codes` row for
   each `vectors` row and for each stored vector of a version the batch narrows, widens or
   restores ([code rows](content-shards.md#code-rows)); and the rows an entry carries
   (`content_batch.CARRIED`): the per-document tables a version keeps, each sealed column
   sealed under the version's document key ([sealing](content-shards.md#sealing)), a legal
   hold's `held_keys` and `hold_waits`, and `document_blobs`. A carry (`Op.CARRY`) writes
   those rows alone, and no head, for a version of its document with a head row (step 1), so
   a legal hold's kept keys and waits reach the batch log too. A new version's
   `content_version` is the writer's clock in nanoseconds, past every version of its
   document that step 1 read a head row of, `withdrawn`, `taken_back` and `erased` ones too.
   Every earlier batch of the bucket is closed before step 1, so a write retried after its
   heads did not land takes a version of its own: a version's rows are sealed only under the
   document key its newest head wraps. A retried insert resends the same bytes, and a replay
   inserts the logged sealed rows and never seals them again. The one exception is a batch
   whose log row left with the TTL before its close ([epochs](#epochs)): it gets no
   `withdrawn` head, so a retry whose clock still trails its version can take that version
   again and seal it under a second key. A change that keeps the content (a metadata change,
   a narrowing, `hidden_visible`) writes one head row and, of these, only the rows of the
   groups it names and the code rows of a version it narrows, widens or restores; a restore
   that carries its version's segments indexes them again. A restore of a deleted version
   first inserts its marker in `pass_sets` (`content_batch.restore_marker`), answered
   before any other row goes, so a masking delete that could take the rows it writes
   leaves the version while its head can still land ([the masking
   pass](content-shards.md#the-masking-pass)).
5. **Heads.** The commit point. The insert carries a guard beside the start guard
   (`ch.insert_guard`, `content_placement.head_guard`): it lands only while the
   namespace's `placement` row is `active` at the writer's generation, or, for an erasure
   step's `erased` heads, `draining` on a move's source copy. A refused head reads the
   directory row again and answers `ERASURE_RUNNING` for a `dropping` namespace,
   `reason: "namespace_restoring"` for one being restored, or `reason: "namespace_moved"`.
   A head insert that fails otherwise, a cut connection or a driver error, may have landed:
   the batch answers `outcome_unknown`.
6. **Lease re-check.** The renewal statement by name and nonce (`ROW_RENEW`), which finds
   nothing once another take replaced the row: the batch then answers 503
   `BACKEND_UNAVAILABLE` with `reason: "outcome_unknown"` and `outcome_unknown: true`, never
   success, and so it does when the re-check is not answered.
7. **Sync entries.** Last, so a source's cursor never passes an entry that did not land.
   The batch is committed by then: a sync entries insert that fails is logged and the batch
   answers its results, as a crash at that point would leave it. The source's cursor stays
   behind entries that landed, and its next sync sends them again.

A batch that ends a version (a write over a live one, a deletion, a take-back, an erasure)
or moves one to another access group marks its namespace for the recount of `term_df`
(`content_postings.mark_recount`) once its heads land, before the lease re-check; a mark
that fails leaves the batch to the holder's close, which marks it, and the write is
answered. The recount counts only versions whose newest head is `live`. Every insert names
no `ins_time`, which the server sets, and none is a mutation or a lightweight delete.

An erasure step sends two kinds of entry (`content_batch.ERASURE_OPS`): an `erased` head,
which keeps the version's keys, address, revision and content hashes and nothing else of
its row, and a scrub, a head row of the version in its state that sets only the person
columns it names to `<erased>` ([erasure](content-shards.md#erasure)).

A batch's CPU work runs off the event loop, on the process's one build thread
(`content_writer._BUILDS`), which every bucket's batches share a step at a time: a new
version's segments, postings, pairs, sealed rows and head, a carry's and a restore's rows,
the batch log's payload (`content_batch.payload`), the rows' grouping into inserts, and a
take's read of the heads of the batch it closes (`content_batch.heads_of`), which parses the
tables before the heads a row at a time and none after them. The loop keeps the statements,
and the client turns an insert's rows into value tuples a slice at a time
(`ch._value_lists`), so a hundred thousand postings leave the loop free between slices. The
thread shares the interpreter lock, so it adds no parallelism; it keeps any one step from
holding the loop for the length of a batch. A full collection of the garbage collector holds
the lock too, and walks every list a batch in flight keeps: the client sends the rows as
tuples, which the collector stops tracking, and a table's list of rows reaches the client
without a copy.

## Knowledge writes

`server/knowledge/app/content_documents.py` submits each knowledge write as a batch of its
namespace's writers, built from what the Postgres commit (`pg_documents.commit`) takes: the
loom.documents rows of one namespace, each over the content version its writer read, with
the chunker's cut of each row that stores new text. No op calls it yet; the switch to
content shards routes each knowledge write here. Each row is one entry:

- a row with a cut writes a new version (`Op.WRITE`): its segments from the chunker's
  windows, with their contexts and the row's hidden spans, the group its access list names
  (`content_cutover.document_group`), the head's plain columns and sealed metadata as the
  [cutover copy](content-shards.md#the-cutover-copy) builds them, the per-document rows it
  carries and an upload's original, `document_blobs` rows of at most 64 MiB sealed under the
  namespace's source-0 sealing subkey (`content_seal.seal_original`);
- a row that keeps its text changes the head (`Op.METADATA`);
- a tombstone deletes the version its writer read (`Op.DELETE`).

An entry is refused as the Postgres commit refuses its row: `HeadMoved` for a head past the
one read, before anything is sent; `DocumentErased`; 423 `LEGAL_HOLD` and 503
`HOLDS_UNREADABLE` from step 2, which is the hold check, worded by what the row would do
(delete or move the document, or drop its source tags); `QUOTA_EXCEEDED`, or 429
`RATE_LIMITED` for the bytes an org may write in an hour
([quotas](content-shards.md#quotas)). A refusal of one row leaves the call's other rows
written, where the Postgres transaction writes all or none, so `commit` answers the error of
each refused row by its address, and the op answers each beside the rows written.

`restore` makes a deleted version live again with its stored segments and group
(`Op.RESTORE`), so step 4 indexes them and codes its kept vectors. `copy` writes a move's
copy, `take_back` takes it back or erases it (`Op.TAKE_BACK`, `Op.ERASE`), and `carry`
writes a stored version's per-document rows alone; [shard writes](#shard-writes) places each
in main's restore and move.

A source's sync turn passes its `sync_entries` rows (`shard_sync.entry_rows`) with its
document rows, as an entry of their own (`Op.SYNC`) beside the first row, which its batch
inserts after its heads (step 7) whatever the rows' refusals; a turn that changed only its
maps sends them alone (`sync_turn`). The turn writes its cursor head with `shard_sync.put`
once the batch answered ([sync state](content-shards.md#sync-state)). A batch of sync
entries alone raises when their insert fails, as nothing else of it landed; a batch with
heads logs the failure, being committed.

`shard_heads.head_lists` and `head_lists_with_metadata` answer `documents.committed_lists`
and `committed_lists_with_parts` with the same signatures. `loom authority migrate` writes
a ClickHouse-authority deployment's documents onto shards through these batches once the
switch routes the ops here.

### Shard writes

Each writer of a document or per-document table under the Postgres authority is in a ledger
with, for each table it writes, the shard write its call site switches to, taking the inputs
the call site has, or a reason it has none: the table goes at step 9 of the
[cutover](content-shards.md#the-cutover-copy) with nothing in its place.
`tests/unit/test_content_shard_writers.py` holds the ledger, finds the writers by the
statements that name those tables and by their calls of the store writes of the documents,
their chunks and the cursors' members, and fails on one it does not list. It also finds
each write function of an effects store module by its statements, and fails on one that has
neither a shard write nor a reason. No op, worker, boot step or CLI command calls a shard
write yet.

`content_documents.insert_many` and `insert_one` are `documents.insert_many` and
`insert_one` on the rows' shard. Before they send anything they refuse the whole call where
main does, in main's order: a deletion that a legal hold keeps, naming every held document,
or `HoldsUnreadableError` when the holds cannot be read; a live row the suites' admission
does not name (503); an unfinished erasure that may reach the namespace
(`ErasureUnfinished`); a source whose head is not the version its writer read (`HeadMoved`);
a dropped source tag that a hold keeps; and a call that takes the org past a limit by what
it adds in all (`content_quotas.refuse_call`). Then they record a removal's governance
records (`governance_journal.record_pending`) and send the rows as one batch. A head, hold
or usage that changes after these reads refuses its own row alone, as the writer checks each
entry again. The writer counts a batch's deletions before its additions, and each writer
bucket checks its own part of the call, so an addition that a deletion in another bucket
makes room for carries it as `retiring`: a call at the org's documents limit that deletes
as many documents as it adds is written whole, as on main. A deletion its writer then
refuses, its head or hold changed since the reads, leaves that addition written. A deletion
whose batch commits before that addition is checked is counted twice, in the org's usage and
as `retiring`: until the addition's batch commits, another addition of the org is admitted
past the limit, one document for each such deletion, where main's transaction refuses it.

`content_ingest.publish` is an ingest run's publish, and that of a hidden-text recheck that
cuts the text again: the document row, the run's cut with each chunk's mark
(`ingest_run.chunk_marks`) and the originals the row serves (its upload or transcript and
its artifact), read once the checks passed, as one write. `content_ingest.recheck` is a
recheck that keeps the live version's cut: it writes that version's segments with each
chunk's new mark. A row's times are kept to the second, as main's head keeps them, and a
tombstone keeps its sealed metadata, its deletion time among it, so a shard write leaves the
rows the cutover copies of main's result.

A move is three calls, as on main: `copy`, the `insert_one` of the source's tombstone and
`take_back` are its `_copy`, `_delete_source` and `_remove_copy`, each switched where main
calls it, so the move's checks between them (the erasure ledger, the source's head) stay as
they are. A crash between the copy and the tombstone leaves two copies and never none, and
a rerun reads the copy's head and moves again. The copy takes main's row with the columns
`source_originals` clears, and the source's version cut again at its stored windows with
each chunk's stored mark (`segments.marks`). Its originals are those the source's shards
hold, opened whole and sealed again under the target's subkey (`source_originals`, main's
`_store_originals`): once main's blob store is gone, the shards hold the only copy. An org
at its documents limit takes the copy, as main's `org_quota.retiring` does: its entry names
the live document the move deletes after it (`retiring`). The switch catches
`MOVE_REFUSALS` where main catches `writes.STORE_REFUSALS`: a tombstone refused with nothing
of it sent (`HeadMoved`, `DocumentErased`, `ErasureUnfinished`, `LEGAL_HOLD`,
`HOLDS_UNREADABLE`, or `ERASURE_RUNNING`, which main's store never raises) takes the copy
back. One that says an erasure reached the source or may reach it (`MOVE_ERASED`:
`DocumentErased`, `ErasureUnfinished`, `ERASURE_RUNNING`) gets each version the copy wrote
erased, so the [masking pass](content-shards.md#the-masking-pass) deletes its rows, which
hold the erased text. Any other takes the copy back while it is still the document's head,
its rows left on the shard unserved, and the address then has no head, as on main, whose
take-back deletes the Postgres head.

The copy is a new version in its namespace, and its writer reuses vectors only from that
document's live version there, so the [embedding
drain](content-shards.md#the-embedding-drain) embeds each moved chunk again, and its text
counts toward the org's bytes written in the hour. Until the drain reaches it, the copy is
found by the lexical leg alone, where main copies the vector rows with the chunks. This is
the cost of a batch that reads and opens only its own namespace's rows and keys: reusing the
source's vectors would have the target's writer open another namespace's document key and
read another shard's vectors.

`restore` is a restore's write-back (`restore._write_back`): it takes the row main writes
back, so the restored head carries its head columns and sealed metadata and clears what main
clears, such as an original the sweep took. It refuses as main does: `HeadMoved` for a head
that is not the deleted version, `DocumentErased` for an erased version, and an org at its
documents limit. The restore's undo is the tombstone `insert_one` writes; when an erasure
may reach the document, `drop_restored` erases the version made live again at once, as
main's `_drop_restored` deletes the row.

`put_sync` is the `pg_cursors.put` of a source's sync state (`sources.write_state`), which
the mirror and source-worker syncs write beside their documents' rows (`insert_many`,
`insert_one`). It reads the members the shards hold of the head, sends those that changed
and an empty one for each gone as a batch of their own, then writes the head: that batch
raises when its insert fails, so the head never passes entries that did not land. A cursor
head with no members, such as the blob sweep's positions, is `shard_sync.put`, and the boot
copy of the states ClickHouse kept is `shard_sync.copy_page`. An access mirror's sets
(`server/knowledge/store/access_sets.py`) have no shard write: they are kept outside the
Postgres authority alone (`mirror_access_sets.kept`), and a shard's head names its access
group.

`content_effects` holds the shard writes of the effects that write per-document tables, each
taking what its store write takes. A row goes as a carry of the namespace's writer
(`Op.CARRY`), which seals it under its version's document key, in the shape the cutover
seals a cell row in, onto a version of its document (`content_documents.Versions.place`):
the one it names (`doc_version`), or for a row that names none, the newest at its
`revision`, else the newest, of the versions that did not end, as the cutover places main's
row (`content_cutover.carried_version`). A call's rows go in one batch per namespace once
each row has a version to go onto: a row of a document with no version, a row naming a
version its shard does not hold, and a row whose version was withdrawn, taken back or erased
refuse the whole call before any batch is sent, as the writer refuses such a carry.

The ledger (`tests/unit/test_content_shard_writers.py`) lists each call site that writes rows
before its document's write. The switch moves a document's held rows and a catalog row a
dataset (`BEFORE_THE_DOCUMENT`) into the document's own write (`commit`'s `carried`, built by
`content_effects.carried_rows`). A snapshot's rows and the catalog rows naming them
(`AFTER_THE_DOCUMENT`) land after the write instead, a page of at most
`content_effects.SNAPSHOT_PAGE` rows a batch, as main inserts them a statement, then the
catalog rows, so no batch holds a whole snapshot and no read finds a catalog whose rows are
not all in; `carried_rows` refuses a snapshot's rows. A carry adds no document and no byte
and a hold keeps no carry, so a hold, a quota or a user's erasure refuses an effect no more
than main.

A shard holds none of the cell's views, so a shard write writes a link's reverse row and a
facet's item-keyed copy itself. A write that rewrites stored rows (a turn map's link, a
relabel of held rows, a carried decision, a snapshot's copy, a source's retraction) reads
only those rows off the document's shard, opened, a snapshot a page at a time, and carries
them again: at their own version, or for a carried decision at the floor, under the floor
version's writer, so an erasure of that writer reaches it through the version's head. A
delete (the held values a document's new text dropped, a purged value's older versions, a
replaced snapshot) is main's statement on the document's shard, run by the shard's writer
service and not waited for where main's is not, under the same governance journal path; a
shard's restore deletes a purged value's older versions again, since no batch log carries
that delete ([restore](content-shards.md#restore)). A source's link and alias tombstones
stay on the cell (`item_links.retract_owned`). A delete of rows no read serves any more,
which the [retired-version purge](content-shards.md#the-retired-version-purge) takes on the
shard, and the catalog's projection onto the cell have reasons in the ledger instead.

## Embedding

The embedding drain ([content shards](content-shards.md#the-embedding-drain)) returns each
vector to its document's bucket writer (`content_writer.submit_vectors`), on this process or
forwarded to the holder, every bucket's part at once, with what its `vectors` row holds: the
int8 values and scale, the digest of its embedding input under the version's document key,
and its chunk's `hidden` flag and passage. A vector whose values are not int8 or not as many
as its model's `prefix:<dims>:` label names (1,024 for an endpoint's model), or whose scale
is negative or not finite, is refused where it is made (`content_batch.Embedded`), so it
never fails the batch it would join. The bucket's next batch, `content_writer_batch_seconds`
after the first change queued, reads the heads of the vectors' documents in step 1's heads
statement and inserts each vector as a `vectors` row, with its code row, among the rows of
step 4, logged with them but for its code row, only while its version's newest head is
`live`, no entry of the same batch ends it and its model is one of the namespace's. A vector
whose version stopped being `live` after it was queued, or whose model a switch retired (as
the batch's cached directory row names the models), is dropped, and its caller is told
which. The batch's `metering` row takes each vector it inserts off its model's count of
chunks without one. A batch of vectors alone writes no head: its rows are of versions
already committed, and it answers `outcome_unknown` when its lease re-check fails. The
writer is the only process that inserts vectors, so its lease fences embedding as it fences
every other write.

The writer of a namespace's lowest bucket on a shard trains that shard's slice under its
lease: a batch starts a check of its own, at most one every
`content_training_check_seconds`, that trains each space that is due, beside the batches,
with its inserts sent as theirs are ([training](content-shards.md#training)). A release, a
handover or a lost lease stops it, and a stopped training's generation is deleted by the
next check.

## A change of bucket count

`content_writer.change_buckets` (`loom content buckets`) changes a namespace's writer-bucket
count while its writers are stopped. Before it stops any, it refuses a count the namespace's
shard entries cannot take and a namespace with an unfinished
[move](content-shards.md#moving-a-namespace) (`content_directory.bucket_plan`), as its dry
run does:

1. It takes every writer lease of the namespace at once, each by a [handover](#leases) on
   request, or after the full wait from a holder that does not answer or whose stop fails,
   so the namespace waits for its slowest take alone.
2. It starts an epoch in each old bucket, which closes that bucket's last epoch as a take
   does, so a batch that did not land gets its `withdrawn` heads even when the bucket is
   gone after the change.
3. One Postgres transaction writes the new count and the shard entries for it, and inserts a
   released lease row for each bucket that has none
   (`content_directory.set_writer_buckets`). A document never changes shard: each shard
   entry's first and last key must fall on a bucket edge of both counts
   (`content_directory.bucket_change`). Only an `active` namespace with no unfinished
   [move](content-shards.md#moving-a-namespace) changes, and only to another count.
4. Only then does it release the old buckets' leases.

A bucket's next holder starts above every epoch of its namespace on the shard
([epochs](#epochs)), so its heads sort above those another bucket wrote for the documents it
took over. A head change that moves a version to another access group, or a restore that
indexes it again, names the writer's bucket on the head, since the group's index is that
bucket's. A process that still holds the old count sends a change to the wrong bucket: the
holder refuses it with `reason: "namespace_moved"`, and the caller retries once its
directory cache has the new count. A take refuses a bucket past the count the same way,
before it takes the row. Once it holds the row, which a change must take first, it reads the
count again. When the count changed between the two reads, or that read fails, it releases
the row, or leaves one it took from a holder that stopped unheard to expire so the next take
still waits; then it refuses, or raises the read's error. A bucket left over after a smaller
count keeps its row until the namespace's deletion deletes it, and a larger count that makes
the bucket again takes that row as any other.

## Unanswered sends

Every insert is sent under the lease (`rmt_carry.under_lease`): it starts by the lease's
end, read at each send so a renewal moves it, and runs at most the write limit, or the start
guard refuses it. A send the server did not answer (a cut connection, or one of the errors
that do not end a query) may still land, so the bucket runs nothing else, no batch, erasure
step or handover, until the server reports none of its queries running past their start
deadline, or the send's release time (the send bound after it was found unanswered) passes
(`rmt_carry.unanswered_over`). A renewal meanwhile does not move that time.

## The batch log

`loom.content_batch_logs` is a MergeTree on the cell's service, never on a content shard:
a shard's restore is its backup plus the replay of these rows, so the log must outlive the
shard. One row per batch, ordered by `(org_id, ns_id, writer_bucket, head_version, kind)`:
its payload holds every row the batch inserts, as inserted and sealed where sealed, each
`term_df` row with its delta's deduplication token, but its vector codes, which a replay
computes again, and the row records whether the bucket's previous batch reached its head
insert (`prev_landed`). A holder that ends an epoch writes a `closing` row with its last
batch's outcome. A replay reads one (namespace, writer bucket) since a time in one statement
(`batch_logs.since`).

The table carries `(org_id, ns_id)` and the org's name, and no other identity strings, the
one exception to the identity tuple on every row: a batch holds many documents' rows, each
with its own identity tuple in the payload, as the shard row it replays carries it. A move
of the org between cells finds its rows by `org` ([moving an org](cells.md#content-shards)).

The insert is a waited async insert (`quorum_async_insert_settings`): it returns once the
part holding the row is written, by a majority of the replicas on a replicated service, and
concurrent writers' rows share a part. Its deduplication token is the row's key, so a retry
adds no second row, and a batch number whose log failed is never used again. A process
refuses to start its listener unless the table is SharedMergeTree or ReplicatedMergeTree
with two or more active replicas (`batch_logs.check_replicated`), so no acknowledged log is
lost with a server. A take reads the old holder's last row under sequential consistency on
SharedMergeTree, or after `SYSTEM SYNC REPLICA … LIGHTWEIGHT` on ReplicatedMergeTree.

Each attempt of the insert, a retry's included, starts only while the holder's last renewal
landed within half the TTL (`ch.checked_attempts`), the rule a batch starts by: otherwise a
batch answers `writer_starting`, having sent nothing to its shard, and a closing record
waits for the next renewal, or, at a release, for the next holder's take. The insert is not
sent under the lease, which would make each row a synchronous insert with a part of its own.

A holder whose loop stalls between that check and the send for more than half the TTL plus
the next holder's wait (the TTL plus the send bound) can still land a row after the next
holder read the log. A closing row ends its epoch. A holder writes one only at its epoch's
newest batch number. A take writes one at the newest row below its own epoch when that row
is a batch row, and one at batch 0 of the bucket's newest epoch when that epoch holds no row
([epochs](#epochs)). So a batch row above the lowest closing row of its epoch was written by
a holder past its lease. That batch never committed: its shard inserts started after its row
landed, past the lease, and the start guard refused them. A replay skips it. The exception
is an epoch a take failed to end ([epochs](#epochs)): it has no closing row, so a row a
holder lands there past its lease stays unmarked and a replay takes it for a batch, which
needs two holders stalled past their leases and a take that fails. A later take whose newest
row below its epoch is such a row writes `withdrawn` heads only for versions that have no
head, which no read serves, so nothing changes.

Rows leave with their day's part 9 days on, with no mutation: a restore from the oldest
backup the 7-day window needs reads them from 8 days and 3 hours back
([backups](content-shards.md#backups)). A document's or a user's rows leave with the TTL.
An org's deletion deletes every row of its `org_id` (`org_scope.BATCH_LOGS`). A namespace
erasure's old `(org_id, ns_id)` loses its rows to one lightweight delete once the masking
pass has dropped its shard rows ([the masking pass](content-shards.md#the-masking-pass)).

## Forwarding

Each process binds the first free port from `content_writer_port`, among
`content_writer_ports`, on its pod's private network, and names `<pod ip>:<port>` in every
writer lease it takes. The listener takes forwarded writes, forwarded vectors and handover
requests, each with the listener's own secret (`content_writer_secret`) as a bearer token:
only the server pods hold it, and a request without it, a caller's or the extractor's token
included, is refused (401). A forward names the (org, namespace) of the sending process's
caller, from its token. A process that does not hold the bucket, such as one that let the
lease go after the sender read the row, answers so (409 `NOT_HOLDER`): the sender reads the
row once more and sends there, or takes the lease, and a second such answer is
`writer_starting`. A forward whose body the holder cannot read is refused (400) before its
writer runs, having written nothing, and the sender answers a server error (500
`INTERNAL_ERROR`) that names no retry, since the same body fails again. A holder that cannot
be reached, its connection refused or not accepted within 2 seconds, is waited out by its
lease's expiry, and the sender answers `writer_starting`, since nothing was sent. A forward
that was sent and not answered, or that the holder failed with an error it did not expect,
answers `outcome_unknown`. The sending side is `writer_client`.

A failure the holder's writer meets before the batch's log that is neither a store failure
nor an answer with a code of its own (`writer_starting`, `namespace_moved`,
`ERASURE_RUNNING`, `namespace_restoring`) also answers `outcome_unknown`, though nothing was
sent: new access groups past the bucket's indexes, a stored key that does not open, a
missing directory row or model, which only a bug leaves, or another bug. The holder's 500
does not say how far its writer got, and a retry meets the same failure: like a local
write's 500 `INTERNAL_ERROR`, `outcome_unknown` names no retry. The holder logs the error at
ERROR with its traceback and the forward's org, namespace and bucket.

## Settings

| Setting                               | Default | What it does                                                       |
| ------------------------------------- | ------- | ------------------------------------------------------------------ |
| `content_writer_lease_ttl_seconds`    | 30      | a writer lease's life past its last renewal                        |
| `content_writer_batch_seconds`        | 10      | the wait from a queued change to its batch (takes a runtime value) |
| `content_writer_idle_release_seconds` | 3600    | how long a lease with no batch is kept                             |
| `content_writer_start_wait_seconds`   | 5       | how long a synchronous write waits for its writer to start         |
| `content_writer_port`                 | 0 (off) | the listener's first port                                          |
| `content_writer_ports`                | 64      | how many ports a pod's processes may bind                          |
| `content_writer_secret`               | unset   | the listener's secret, required with the port                      |
