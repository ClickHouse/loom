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
`server/knowledge/domain/content_batch.py` (the pure checks, rows and order),
`server/knowledge/store/shard_writes.py` (the shard statements) and
`server/knowledge/store/batch_logs.py` (the batch log).

## Where writers run

Every web process under the Postgres authority with `content_writer_port` set can hold
writer leases. A change for a bucket this process does not hold goes to the holder over the
writer listener ([forwarding](#forwarding)); with no live holder, the process takes the
lease itself (`content_writer.submit`). A synchronous write and an erasure step are each a
batch of their own, at once, ahead of the queued changes; any other change waits for the
bucket's next batch, `content_writer_batch_seconds` after the first change queued since the
last one.

## Leases

A bucket's lease is a row of `loom.leases`, `content-writer:<org_id>:<ns_id>:<bucket>`,
with a fencing token and a nonce as every row lease has
([storage layout](storage-layout.md#leases)), and the holder's pod address on the writer
listener (`pod_address`, null for every other lease). The
[content directory](content-directory.md#placement-at-creation) inserts every bucket's row
released when it places the namespace: an empty holder, no address, an expiry already
past.

- **Take.** A take reads the row (`WRITER_STATE`) and replaces it only while it is expired
  or released (`WRITER_TAKEOVER`), or inserts a missing one (`WRITER_INSERT`). Before its
  first insert it waits the lease's TTL plus the send bound (`rmt_carry.send_bound_s`:
  the transit allowance, the write limit and a margin), past any insert a holder that
  stopped unheard could still have running. A released row under
  `LOOM_PG_DURABILITY=synchronous` needs no wait, since no failover loses the release;
  under `local` durability it waits too. A synchronous write that would wait more than
  `content_writer_start_wait_seconds` answers 503 `BACKEND_UNAVAILABLE`
  (`reason: "writer_starting"`) with the wait as `retry_after_s`, having written nothing.
  A take reads the namespace's directory row from Postgres (`read_for_write`), so a
  `dropping` namespace refuses with `ERASURE_RUNNING`.
- **Renewal.** One statement a tick renews every writer lease a process holds
  (`WRITER_RENEW`, over arrays of names and nonces), a tick being a sixth of
  `content_writer_lease_ttl_seconds`. A lease missing from its answer was taken over and is
  dropped; a holder counts itself lost once half the TTL passes with no renewal landed.
- **Release.** A holder that ran no batch under a lease for
  `content_writer_idle_release_seconds` releases it, and a process releases every lease at
  shutdown: no batch starts, the running one ends, every unanswered send ends, the closing
  record is written, and the row goes back to the released form (`WRITER_RELEASE`), so the
  next take under synchronous durability waits for nothing.
- **Handover.** An operation that needs a namespace's writers stopped (a move, a restore, a
  change of bucket count, a namespace erasure) asks each holder over the listener to hand
  its lease over (`take_for_operation`): the holder stops as at a release and writes the
  successor's holder, nonce and address with a new token (`WRITER_HAND_OVER`), and the
  operation needs no wait. A holder that does not answer within the TTL is waited out,
  and the operation takes the lease with the full wait. While an operation holds the
  lease, a write forwarded to it answers `writer_starting`. Its hand-back releases the row.
- **Sweep.** The leader's lease sweep (`ROW_SWEEP`) leaves rows named `content-writer:*`:
  a released row stays until its namespace's deletion deletes it, so a namespace idle for
  hours still takes its lease with no wait.

## Epochs

Each holder writes under an epoch, a `UInt32` per (namespace, writer bucket) above every
epoch of the bucket: its first statement reads the bucket's highest epoch from the shard's
`writer_epochs` and inserts the next. A head row's `head_version` is the epoch above the
batch number within it (`content_batch.head_version`), so every head a holder writes sorts
above every head of the holder before it. A holder that would pass the last batch number
closes its epoch and starts the next.

A take checks the previous epoch's last batch-log row. When that holder wrote no closing
record, the new holder writes it: the batch landed when the shard holds a head of its head
version, read under sequential consistency. A batch that did not land gets a `withdrawn`
head, at batch 0 of the new epoch, for each version it created that has no head (a
(document, content version) its log names with no row in `heads`), never for a version that
already has one, whose acknowledged head stays its newest; and its namespace is marked for
the recount of its term counts.

## The batch

1. **Heads.** One statement reads the newest head of every version of the batch's
   documents, and of each document an entry carries columns from (`built_from`), on its
   shard. An entry is refused `DocumentErased` when its own revision or content hash, the
   version it read or a `built_from` version has an `erased` head; `HeadMoved` when the
   document's head is past the one it read (`over`), or another entry of the batch writes
   the same document first; and `conflict` when its `expected_revision` is not the live
   revision. An erasure step is refused only for a version with no head.
2. **Keys and holds.** One Postgres statement reads the key that seals each write's new
   version, the keys of the stored versions the batch opens and the namespace's active
   holds (`source_keys.batch_keys`; a mirror's are its namespace's, projected to their
   source targets). A new source address's first key is made by one more statement. An
   entry that deletes a held document, or drops a `source:<name>` tag a hold keeps it by,
   is refused 423 `LEGAL_HOLD`; with the holds unreadable, or more active than a build
   takes, every such entry is refused 503 `HOLDS_UNREADABLE`.
3. **Batch log.** The batch's row of `loom.content_batch_logs`, written and acknowledged
   before any shard insert ([the batch log](#the-batch-log)). A log that fails stops the
   batch with an error: while the cell's ClickHouse takes no write, writes stop and reads
   go on.
4. **Rows.** In parallel, every one answered before the heads: the new versions' segments,
   their postings, `chunk_terms` rows and `term_df` deltas (each version's delta under its
   own deduplication token), the `vectors` rows reused from the document's live version
   by input digest and the `embed_queue` rows of the other chunks, the `access_groups` and
   `access_members` rows of every group the batch names, and the per-document rows an entry
   carries (`dataset_rows`, `held_keys`, `hold_waits`, `document_blobs`). A new version's
   `content_version` is the writer's clock in nanoseconds, past the version its entry read.
   A change that keeps the content (a metadata change, a narrowing, `hidden_visible`)
   writes one head row and none of these; a restore that carries its version's segments
   indexes them again.
5. **Heads.** The commit point. The insert carries a guard beside the start guard
   (`ch.insert_guard`, `content_placement.head_guard`): it lands only while the
   namespace's `placement` row is `active` at the writer's generation, or, for an erasure
   step's `erased` heads, `draining` on a move's source copy. A refused head reads the
   directory row again and answers `ERASURE_RUNNING` for a `dropping` namespace, or
   `reason: "namespace_moved"`.
6. **Lease re-check.** The renewal statement by name and nonce (`ROW_RENEW`), which finds
   nothing once another take replaced the row: the batch then answers 503
   `BACKEND_UNAVAILABLE` with `reason: "outcome_unknown"` and `outcome_unknown: true`, never
   success, and so it does when the re-check is not answered.
7. **Sync entries.** Last, so a source's cursor never passes an entry that did not land.

A batch that ends a version (a write over a live one, a deletion, a take-back, an erasure)
or moves one to another access group marks its namespace for the recount of `term_df`
(`content_postings.mark_recount`), which recounts only versions whose newest head is
`live`. Every insert names no `ins_time`, which the server sets, and none is a mutation or
a lightweight delete.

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
its payload holds every row the batch inserts, as inserted and sealed where sealed, but its
vector codes, which a replay computes again, and the row records whether the bucket's
previous batch reached its head insert (`prev_landed`). A holder that ends an epoch writes
a `closing` row with its last batch's outcome. A replay reads one (namespace, writer bucket)
since a time in one statement (`batch_logs.since`).

The table carries `(org_id, ns_id)` and no identity strings, the one exception to the
identity tuple on every row: a batch holds many documents' rows, each with its own identity
tuple in the payload, as the shard row it replays carries it.

The insert is a waited async insert (`quorum_async_insert_settings`): it returns once the
part holding the row is written, by a majority of the replicas on a replicated service, and
concurrent writers' rows share a part. Its deduplication token is the row's key, so a retry
adds no second row, and a batch number whose log failed is never used again. A process
refuses to start its listener unless the table is SharedMergeTree or ReplicatedMergeTree
with two or more active replicas (`batch_logs.check_replicated`), so no acknowledged log is
lost with a server. A take reads the old holder's last row under sequential consistency on
SharedMergeTree, or after `SYSTEM SYNC REPLICA … LIGHTWEIGHT` on ReplicatedMergeTree.

Rows leave with their day's part 8 days on (the 7-day backup window and a day), with no
mutation. A content namespace's drop deletes its rows by `(org_id, ns_id)` and an org's
deletion every row of its `org_id`; a document's or a user's rows leave with the TTL.

## Forwarding

Each process binds the first free port from `content_writer_port`, among
`content_writer_ports`, on its pod's private network, and names `<pod ip>:<port>` in every
writer lease it takes. The listener takes forwarded writes and handover requests, each
with the listener's own secret (`content_writer_secret`) as a bearer token: only the server
pods hold it, and a request without it, a caller's or the extractor's token included, is
refused 401. A forward names the (org, namespace) of the sending process's caller, from its
token. A holder that does not hold the bucket answers so, and the sender answers
`writer_starting`; a holder that cannot be reached is waited out by its lease's expiry, and
a forward that was sent and not answered answers `outcome_unknown`.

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
