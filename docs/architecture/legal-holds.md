# Legal holds

A legal hold keeps a namespace's documents from being deleted or moved while a matter is
open. A namespace admin names what a hold preserves (a source's documents, a repository's
document set, or single documents by address), and every path that deletes or moves a
document asks the namespace's active holds first. This page covers the table, what a
hold covers, in the namespace and in its mirror, the
three layers that refuse, what a hold defers and how a release runs it, why a hold
refuses a table TTL, who sees a hold, why placement waits for every server, how an
erasure skips held documents and finishes when they are released, and what an erasure
does to a hold. The caller's side is in
[retention and erasure](../features/memory/retention-and-erasure.md#legal-holds).

A namespace admin places a hold with `knowledge.legal_hold.place` once every server runs a
release whose deleting paths, erasures included, all honour holds.
[Placement](#why-placement-waits-for-every-server) explains why.

## The row

`loom.legal_holds` is a `ReplacingMergeTree(version)` sorted by
`(org, namespace, hold_no)`. Every change writes a new version of the whole row, at
`version = max(now in nanoseconds, the old version + 1)`, so a change never sorts below
the row it replaced.

| Column                                   | Holds                                                                                                                                   |
| ---------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `hold_no`                                | The hold's number in its namespace, shown as `H-7`. Numbers restart in each namespace and are never reused.                             |
| `state`                                  | `active` or `released`.                                                                                                                 |
| `reason`                                 | The matter, as the admin wrote it.                                                                                                      |
| `targets`                                | `(kind, value, source_id)` tuples: `source` with the source's name, `repository` with a repository's id, or `document` with an address. |
| `placed_by`, `updated_by`, `released_by` | The admin subjects that placed, changed and released the hold, with their times.                                                        |
| `erased_at`                              | Set when the namespace's erasure ran while the hold was active.                                                                         |

Every hold write of a namespace takes the cluster lease `legal_holds:<org>:<namespace>`.
Reads take no lease: they read `FINAL`.

## What a hold covers

- A `source:<name>` target covers every address of the namespace whose head row carries
  the tag `source:<name>`, whatever other `source:` tags it has: live documents, and
  deleted ones still in their restore window, since a tombstone carries the tags of the
  head it deleted. It also covers documents the source writes later and the documents of
  a source added again under the same name, since a document carries no source id.
  This errs toward keeping evidence. To stop covering them, an admin removes the target.
- A `document` target covers one address, whatever its tags. It preserves a document that
  no source wrote, and a document whose tags changed before the hold.
- A `repository` target covers the repository's document set in the namespace: every
  address under `repo-doc:<id>:`, live or deleted, whatever its tags. It goes by the
  address alone: a source's document that links the repository carries its `repo:<id>`
  tag too, and no repository target holds it. A target names the repository by its
  `repo:<id>` tag, its 10-hex id or its git remote where that names a host, an owner
  and a name, and is stored as the id;
  `place` refuses one with no document of the namespace (`detail.reason`
  `unknown_repository`).

A refusal that names a target's value (`detail.reason` `unknown_source`,
`unknown_document` or `unknown_target`) writes it as a quoted name, whole between single
quotes with its escapes or as `(name not shown)`, by
[the rule for a name in an error text](../reference/errors.md#the-error-envelope-over-http).
A refusal of a `knowledge.legal_hold.*` op that names the namespace writes it by the same
rule. A `hold_id` string that does not read as a hold's id is refused with
`a legal hold id is H-<number>, where the number is at least 1, has no leading zero and has at most nine digits`.

Coverage reads the head row of each address (`loom.documents FINAL` in SQL,
`argMax(tags, version)` in Python), never an older version. `loom.documents` keeps one
row per address after a merge, so an older version is not lasting evidence: a hold
preserves what the address holds when it is placed, and the text of a rewrite made before
the hold is already gone.

Under the Postgres authority a read by address (the refusal of a delete, a move, a retag or
a retirement, a sync turn's retirements, a source's thread retention and its rolling purges
and stamps, the retired-version purge, the attribution opt-out, a person's erasure, its
preview and its purge of the decisions just mined from a held document,
`speaker_saga.after_mined`) also counts the `source:<name>` tags of the head committed in
Postgres at the address, published to ClickHouse or not, live or deleted
(`legal_holds.held_documents`, `legal_holds.assert_not_held`): such a read takes a document
as held when either head carries a held source's tag.

A write that would drop a held document's `source:<name>` tag (`knowledge.add`,
`knowledge.upsert`, `knowledge.bulk_add`, `knowledge.update_metadata`, `knowledge.ingest`,
and a `knowledge.move` whose copy replaces a deleted document at its destination) is
refused like a delete, since the hold would stop covering it. Each checks before it
claims the source and again under the claim. A `knowledge.add`, a `knowledge.upsert`,
or a `knowledge.bulk_add` entry written alone checks a document its caller isn't served
against the target's holds, which it reads before it claims the address whatever the
address holds, and reads again under the claim once it reaches its commit
([one current version per key](labels.md#one-current-version-per-key)). Such a write that
would remove a held document under the other name of its address, the namespace or its
derived shadow, is refused once it has passed the checks of what it sends (an original
that is no base64, the store's row check, a required suite, the org's documents limit)
and its text is chunked, before it stores anything or embeds: 423 when its caller is
served that document, as a delete of it is (to a namespace admin it names the holds),
and 422 `row_key_held` when it isn't. A hold placed since the write first read the
holds, found in the holds it reads under its claim, refuses it there before it stores
anything. One that removes nothing, an `unchanged` write, a guarded `conflict` or a
draft, isn't refused for it, nor is one those checks refuse, unless it lands in the
shadow, where a person's kept version is stored, and its caller is served no live
document there: then a held target document that it isn't served refuses every write
422 `row_key_held`, as a hidden kept version does. An ingest job whose publish would drop
the tag fails with `error_code` `legal_hold`, worded for any reader of the job's status.

### In the namespace's mirror

A source synced into the namespace's mirror (an `acl-<hex>` namespace no token names,
named in the mirror registry) keeps its copies there, so a hold on such a source keeps
them there. A mirror holds no holds of its own: the hold reads of a mirror (`active_rows`,
`HELD_TARGETS_SQL`, the erasure's held reads) take the source targets of its namespace's
active holds, projected under the mirror's name. The registry names a mirror's namespace:
`loom.knowledge_mirrors` in Postgres under the Postgres authority, in ClickHouse
otherwise, so it is read first and each statement built on the fragments binds the
(mirror, namespace) pairs as `{held_mirrors}` (`held_params`) beside `{held_ns}`. A mirror
the registry does not name reads no hold. A mirror written `deleted` keeps its pair,
since its copies may wait for an erasure. A document or repository target names an
address of the namespace, and the same address in the mirror is another document, so
neither applies there (`held_set_in`). Every SQL statement built on these fragments, the
release leg's and the purges' among them, reads a mirror the same way. A refusal in a
mirror names no hold, since nobody administers a mirror. A sync write of a mirrored
source's meeting or chat item, and the turn backfill of its transcripts, read the
mirror's holds too: a copy a hold on its source covers keeps a suppressed speaker's
turns, and its wait row in the mirror has the release erase them
([speaker erasure](speaker-erasure.md#legal-holds-and-release)).

A hold's coverage counts the namespace's own copies of a mirrored source (none) and
answers `mirrored: true` on that target: the copies in the mirror are kept and not
counted, and their deferred retirements are not counted on the hold. No namespace admin's
read reaches a mirror.

### In the namespace's derived shadow

A labelled document of the namespace is stored in its derived shadow
(`<namespace>~derived`, [labels](labels.md)). It is the namespace's own document, stored
apart under a label, so every target of the namespace's holds keeps it: a source, an
address and a repository alike (`held_set_in`). A shadow holds no holds of its own, and its
namespace is its name less the suffix, so no registry is read: the hold reads of a shadow
(`active_rows`, `holds_versions`, `active_namespaces`, the erasure's held reads) take its
namespace's active holds, and each statement built on the fragments binds the
(shadow, namespace) pairs as `{held_shadows}` (`held_params`) beside `{held_mirrors}`. A
namespace erasure, whose scope names the shadow, and a user's erasure, which reaches every
held namespace's shadow, keep a held shadow document with a wait row as any held
document, and the funnel refuses its tombstone. Unlike a mirror's, a shadow's documents
are the namespace's own, so its wait rows count under the namespace: an erasure's
`held_skipped` and `waiting_on_holds`, and, for a caller whose labels hide no document of
the namespace ([counts and labels](#counts-and-labels)), a hold's `waiting_erasures` and a
release's `would_run.erasures`, where a shadow document counts apart from the namespace's
document at the same address and only where the caller is served its head. A hold's
coverage counts the namespace's own documents alone.

### Held values

A value the secret screen holds aside ([held values](../features/knowledge.md#held-values))
is no part of a document's text: the text holds its placeholder, and the sealed copy is a
row of `loom.knowledge_held_items` that follows the live text. A hold covers the document's
text, placeholders included, as any other text, and refuses the purge of one of its held
values, which deletes the document's versions below its rewrite. It keeps no sealed copy
apart from the live text: a write whose text drops a placeholder deletes that value's held
row under a hold as without one and reads no hold for it (`screening.retire_dropped`), and
a purge's decision empties the sealed copy once its first read has passed. An erasure
leaves the held values of a held document with the document.

## Three layers

1. **The ops refuse up front.** `knowledge.delete`, `knowledge.bulk_delete`,
   `knowledge.move`, `knowledge.source.exclude` and a `knowledge.source.held` purge,
   which deletes a document's versions below its rewrite, call `assert_not_held` before
   they write, and answer 423 `LEGAL_HOLD`. The purge calls it again after its rewrite,
   right before it deletes: a hold that covers the document then answers the same 423, the
   decision and the rewritten head stand, no version of the document is deleted, and the
   same call sent again after the release deletes them. The first read is the one that
   stands before the value's sealed copy ends: the decision the purge stores next empties
   it, so a hold placed between the two reads keeps the document's versions, the rewritten
   head and the decision, and no sealed copy ([held values](#held-values)). A hold placed
   after the purge's second read keeps none of those versions: the purge reads the holds
   once more only for their originals
   ([older versions and originals](#older-versions-and-originals)). A bulk delete or a
   move with any held document writes nothing, and its `detail.held` names every held
   address of the call, in the namespace `detail.namespace` names (a move's destination
   for a deleted document there). A namespace admin's refusal names the holds
   (`detail.hold_ids`); anyone else's names none, and neither does the refusal of a
   request [narrowed to an audience](sharing.md#reading-for-an-audience).
2. **The funnel refuses every tombstone.** `server/knowledge/store/documents.py`
   `insert_many`, which every document write goes through, reads the holds of each
   namespace it tombstones in and refuses a held address with the same 423. A derived
   shadow has no holds of its own: a tombstone stored there is checked under its
   target's holds, and the refusal names the target. Under the Postgres memory authority
   this runs before the head commits.
3. **Internal callers keep the document.** The sync's retirement of an absent document,
   a removed source's retirement, a repository's document retirement and the undo of an
   interrupted restore catch the refusal, log it and leave the document as it is. The
   background deletions among them also record what waits
   ([What a hold defers](#what-a-hold-defers)). A
   restore whose undo is refused that way answers the failure that interrupted it
   (`PUBLICATION_PENDING` says the restore is committed), never that the restore was taken
   back. A move whose delete of the source is refused takes that document's copy back,
   and its other documents still move: the call answers the refusal for that document
   alone, worded so, with `detail.moved` naming the documents it moved.

## Fail closed

When the holds of a namespace can't be read, every document of it is held. The ops answer
503 `HOLDS_UNREADABLE` with nothing changed, except a move that meets it for one document,
under that document's claims or when the erasures waiting on its address or on the one it
would take can't be read: that document stays, and the call keeps the other documents it
moved (`detail.moved`). A `knowledge.source.held` purge that meets it at its second read
is an exception too: its decision and the rewritten head stand, and no version of the
document is deleted ([held values](../features/knowledge.md#held-values)). So is a
`knowledge.bulk_add` call's batch that meets it while it removes the heads its caller is
not served one at a time, after the store refused their one removal for a single head: it
stores no row or draft, and the heads it removed alone before stay removed, as after a
single write that removed them
([one current version per key](labels.md#one-current-version-per-key)). A source
worker's commit is another exception: it also answers the code when a hold placed since
its read kept a copy it reports gone, and for either cause the copies past retention it
already removed for good stay removed
([a worker subject's turn](document-sources.md#a-worker-subjects-turn)). A last commit
that reports revoked access is recorded while the holds are unread: the copies it reports
gone are retired with the source's other copies, a retirement that keeps every copy the
holds might cover. The funnel refuses the tombstone with the same 503; the internal
callers keep the document. A namespace with more than 200 active holds, which the server
never writes, also reads as unreadable. A `knowledge.add`, a `knowledge.upsert` over the
wire, and each `knowledge.bulk_add` entry written alone read the target's holds before
the claim whatever the address holds, and again under the claim once the write reaches
its commit; a `knowledge.bulk_add` call's batch, when the caller's label scope leaves out
rows of the target or the target may hold a tombstone a labelled write left
(`documents.judges_deleted_heads`), reads them before its claims and under them whatever
its addresses hold. So a hold on a document the caller isn't served is decided after the
statements of a write at an empty address
([one current version per key](labels.md#one-current-version-per-key)): while the holds
can't be read, more than 200 of them included, every such write answers 503 and stores
nothing.

## What a hold defers

A background deletion that meets a held document leaves it live and writes a `deferred`
record in `loom.document_removals`: the address, the cause, the source, the hold numbers
that covered it and, for a deletion that needs one, its change id. The record's id is
`hold:<cause>`, so a second deferral of one address for one cause is the same record.
The Holds and erasures page, `loom holds show` and `would_run` count these records by cause.

| Path                                                                                                       | Cause                                                         | After the release                                                                     |
| ---------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| A complete listing's retirement of a document gone from the store                                          | `store_retired`                                               | Retired, unless the store lists it again first (the record is cancelled then).        |
| The old address of a renamed document                                                                      | `store_retired`                                               | Retired.                                                                              |
| `knowledge.source.remove` with `delete_documents`                                                          | `source_removed`, change of the removal                       | Deleted for good: the source was removed with its documents for good.                 |
| A removed source's documents retired without a removal for good                                            | `source_retired`                                              | Retired while the source stays removed; cancelled when a source of that name is back. |
| An assigned source's copies retired by the retirement queue                                                | `source_retired` or `copy_expired`, change `retirement_queue` | Cancelled: the queue retries the copy and deletes it once the hold is gone.           |
| A source worker's report that a copy is gone, denied or absent                                             | `store_retired`                                               | Retired.                                                                              |
| The privacy purge of a removed document, and its repair of a live head                                     | the removal's privacy cause                                   | Deleted for good once an evaluator for the cause is registered; until then it waits.  |
| A revocation purge of a rolling source's copy                                                              | `credential_revoked`                                          | Deleted for good, unless the same registration read its upstream again since.         |
| A revocation purge of a removed rolling source's copy                                                      | `source_removed`                                              | Deleted for good: its terms keep no copy once the source is removed.                  |
| A complete listing's retirement of a mirrored source's copy, in the mirror                                 | `store_retired`                                               | Retired, unless the store lists it again first.                                       |
| A repository document whose file left the tree or the selection                                            | `store_retired` under `repo:<id>`, change `retirement_queue`  | Cancelled: the repository's next ingest pass retires the document.                    |
| A revalidation pass's retirement of a copy its upstream answered gone, or of the address a moved copy left | `store_retired`                                               | Retired.                                                                              |

A sync turn reads the holds once and checks each document before it asks the store
whether the document is gone, and a document already recorded is not asked about again,
so a long hold costs no store lookup per document per listing. An address the listing
names again at its own address cancels its `store_retired` record. A removed source's
pending delete is cleared once only held documents are left. When the holds can't be
read, the turn retires nothing; a refused tombstone (a hold placed since the check) is
recorded with the numbers a fresh read gives, or with none when that read fails, and the
release leg evaluates it.

An exclusion writes no record: the exclusion list stays, and the next claim of the item
retires the copy once no hold covers it.

The repository document leg runs as the code ingest pass's actor, and its record keeps
that actor, so the release leg only cancels it and never deletes on the leg's behalf.
`source_name` `repo:<id>` attributes the record to the repository in the hold's
`deferred_deletions` and lets the leg find it again, so a later pass that compares writes
no second one; it is never a coverage name. A comparison records the retirements a
hold kept back once its retirements are done, a cut comparison's too: one read of the
holds, one read of each repository's recorded addresses and one write per repository,
however many documents it kept. The leg's head row, which lets a pass at an
unchanged commit skip the comparison, records the newest version of the namespace's holds
read before a comparison in which a hold kept a retirement back. A pass whose holds
version differs compares again, so a document a released hold kept is retired within one
pass, not at the next commit. When the holds can't be read, the leg keeps the document
and records nothing.

### Older versions and originals

Three purges delete rows that no tombstone guards, so each reads the active holds of the
namespaces it is about to purge (`namespaces_with_active_holds`, one keyed read) and runs
today's statement where none is active:

- The retired-version purge leaves every retired version of a held address: in a
  namespace with an active hold it reads which of a batch's purgeable addresses a hold
  covers, by address (`legal_holds.held_documents`), after it reads what may go and
  before it deletes.
- The old-tombstone purge keeps the parses, anchors and open marks of a held deleted
  document. `loom.document_mark_events` still leaves by its partition TTL, which a hold
  can't stop; it holds no document text.
- The original-blob GC skips a namespace with an active hold. It reads the holds for each
  page of namespaces it walks, one keyed read an org of the page, and again next to each
  delete of a namespace's originals, one keyed read, each after one registry read when a
  name is a mirror's: a namespace with a hold at that read deletes nothing more in the
  pass, and one with no candidate to delete costs no read of its own. Once older rows
  merge away,
  nothing says which document an older original belonged to, so the whole namespace
  waits; this costs storage only. A user's erasure does not wait with it: it erases the
  user's own originals of the namespace that no stored version of a held document names
  ([erasures and legal holds](#erasures-and-legal-holds)).

The privacy purge of documents (`document_purge.purge_documents`) is a fourth reader,
whoever calls it: the `knowledge_document_purge` worker, a person's erasure and its
release runner, the attribution opt-out, the held-value purge, a source's purges and its
rolling documents' older versions. Its originals step deletes an original or extraction
artifact of the versions it purged only when no live document, open upload or open job
needs it and no stored version of a document under an active hold of the namespace names
it: the head, an older version whose row is stored, or the head of a deleted document
(`legal_holds.held_originals`).
An open job needs the file it was uploaded with, the transcript it reads and the artifact it
stored.
Ahead of this step a purge of every version of an address deletes the address's jobs created
before its removal, open or finished, under either authority, unless the address was written
since the purge's first read; a job created since the removal stays, and a purge below a
revision or of named revisions deletes no job.
So no job of an address purged whole, created before its removal, keeps an original of the
purged versions; an open job of the address created since the removal keeps what it names, as an
open job of any other address does.
Where a purge leaves the document, an open job of the namespace keeps its file, its transcript
and its artifact until it ends or its row is dropped after its retention (at a merge under the
ClickHouse authority, by the `knowledge_pg_retention_sweep` worker under the Postgres
authority), and the original-blob GC then deletes what nothing names, as it does an original
only a deleted job named, once the namespace has no active hold.
Under the Postgres authority the step also keeps an original that a stored version names at
an address whose head committed in Postgres, published to ClickHouse or not, carries a held
source's tag.
For the hashes its statement over the held documents leaves it reads the holds (one keyed read)
and nothing more where they name no source. Where they name one it reads the addresses of the
namespace whose stored versions name one of those hashes (one statement over the namespace's
stored versions), then the heads committed in Postgres at those addresses (a keyed read, one
statement per slice of the addresses). It reads nothing more where the statement leaves no hash.
A purge in a mirror reads the holds of the namespace the mirror belongs to, after its registry
row, which it reads once. The read sits next to the delete and is made only for the originals
nothing else needs: one keyed read of the holds where none is active, with no read of documents,
and one statement over the namespace's stored versions where one is and, under the Postgres
authority, the reads above for the hashes the statement leaves. An original no held document
names goes in a held namespace too. A kept original keeps its catalog row, its upload records
and its bytes, and nothing is written for it.

A released hold keeps no original at this step, which reads active holds only. Where a
person's erasure waits on the held document, its release runner purges the document's
versions through the same step, which deletes the original unless something still needs
it or a document under another active hold names it. An original no erasure waits on
stays while a live head names it, and is otherwise the original-blob GC's once the
namespace has no active hold.

Four passes of a source read the holds by address beside each batch they rewrite, purge or
stamp (`legal_holds.held_documents`), whatever set each read at its start: the governance
pass before it rewrites a chunk of at most 50 chat threads and before each purge call of at
most 1,000 addresses, the rolling sweep before each purge call of at most 1,000 and before
it stamps each page of at most 10,000 decision edges, or the edges citing the addresses it
kept, which it reads alone ([rolling sources](source-governance.md#rolling-sources)), a
rolling turn (a folder, mirror or crawl turn) before its purge of at most 200, and a
[Slack turn](document-sources.md#governance-on-a-slack-turn) before each of its two purge
calls of at most 100 addresses (older versions, then retired moved days whole), the read
before the second naming every queued day the turn's own set does not cover, at most 500,
and before it writes a thread without its messages past retention: one read for each thread
it is about to render that started before the cut-off and that its own set does not cover,
and none for a thread that started at or after it. An
[archive import](document-sources.md#archive-import) makes that read as it judges a thread,
in its preview and its import, and only for one the cut-off would leave a part of: it counts
and writes the thread by that answer, its write makes no such read, and a hold placed after
the read is seen by the next thread it reads for. The read is the namespace's active holds,
at sequential consistency and as a [decision statement](clickhouse.md#decision-statements):
one keyed statement, after one registry read in a mirror, which reads its namespace's source
targets. Only where a hold names a source does it also read the head tags of the addresses
asked and, under the Postgres authority, the source names of the heads committed in
Postgres, each one statement per slice of the addresses. A hold covers an address by the
address, by the repository it names, or by a source name of either head; before a Slack
turn's write also by the source's own name, which covers a thread with no stored copy. A
thread a hold covers at the governance pass's read is left as it is and owes no purge, and
one a hold covers at a Slack turn's read is written whole and owes none. An address one
covers before a governance purge keeps its versions, and its purge stays owed in the
governance row for the next visit. One covered before a rolling sweep's purge counts in
`rolling_deferred`, and one covered before a rolling turn's purge leaves the turn's queue.
One covered before a page of the sweep's stamps is left unstamped, counts in
`rolling_decisions_held` at a sweep that writes every page of the step, and is kept under
that key for the next sweeps, which stamp it after the release; a hold that names the source
by then leaves the whole page for the first sweep after the release. One covered before a
Slack turn's purge of older versions leaves the turn's queue; a retired moved day one covers
stays queued for its whole purge and takes none of that call's 100 places, and the call
sends the 100 oldest of the days asked that no hold covers at the read. A hold placed after
a batch's read is seen by the next batch: the window is one chunk of at most 50 rewrites,
one thread's write, one purge call, one page of stamps, or the stamps of the edges citing
the addresses a sweep kept. A thread rewritten in a chunk's window is not purged below its
new head, since the purge call that follows reads the holds again. A person's erasure reads
them the same way: its rewrite step (`speaker.rewrite`) before each page of at most 20
documents, its purge of versions before each page of at most 500 records, and the release
runner of the documents its rewrite step listed (`speaker_saga.erase_released`) before each
page it judges and each purge call of at most 500 addresses. A hold placed after a read is
seen by the next one: the window is one page of at most 20 documents, one page of at most
500 records or one purge call of at most 500 addresses.

When the holds can't be read, the org's namespaces of that batch purge nothing and the pass
notes a failure; a held namespace whose read by address fails purges nothing of that batch
either. The old-tombstone purge and blob GC read them again at their next pass; the
retired-version purge walks past them and reads them again at its next sweep.
The privacy purge of documents raises before the delete of an original it could not
check and before it reaches `loom.documents`, so it answers no address of the slice done
and its caller runs the slice again.
Each of those passes that can't read them beside a batch rewrites, purges and stamps nothing
of that batch: the thread leg's visit and the rolling sweep end as a failed one does, a
governance purge call leaves its addresses owed, a rolling turn keeps its queue, and a Slack
turn keeps both queues beside a purge call and writes no thread before a cut. A thread the
turn listed or reads again then ends the turn as a failed one, and a thread of an
[archive import](document-sources.md#archive-import) fails that import's turn, a preview's
too, while the live turn goes on.

## The release leg

Worker `knowledge_source_governance` runs what a release let go. Every 15 minutes, and
every 30 seconds while work is left (`knowledge_source_governance_behind_interval_seconds`),
it walks the namespaces that hold deferred records and runs, per namespace, up to 1,000
records that no active hold covers any more:

1. Each `(source, cause)` group goes to the evaluator registered for the source's kind and
   cause, which answers remove, cancel or keep. A cause with no evaluator is kept, never
   deleted. The registered evaluators:

   | Kind, cause                    | Verdict                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
   | ------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
   | `slack`, `store_deleted`       | remove: Slack answered twice that the message, thread or day is gone.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
   | `slack`, `channel_change`      | cancel when the channel was read again after it stopped (its `read_from` is later than the channel's `stopped_at`) and the head is still live; remove when the channel is still stopped, was removed from the source, or the source is gone; keep when the source's sync state or the heads cannot be read.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
   | `slack`, `optout`              | remove while the source's opt-out reaction is set, or when the source is gone or no longer active; cancel once the reaction was cleared; keep when the source's controls cannot be read.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
   | `slack`, `credential_revoked`  | remove while the revoked-token clock that wrote the record still runs (it began no later than the record's `changed_at`), or when the source is gone or no longer active; cancel once that clock stopped, whether a newer one runs or none, since a newer one's purge hands the document again once it is due; keep when the source's sync state cannot be read.                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
   | `slack`, `excluded_author`     | remove while the source's `exclude_authors` still names every entry that left the copy's messages out (the entries the record's `rule_id` holds, a member or bot id as its sha256), the entry `bot_thread` counting as named while the source's bot thread rule is on and does not keep the copy's channel, by its id or by the name the source's sync state holds for it (the prefixes once every live process runs their migration), or when the source is gone or no longer active; cancel once the list drops one of them; keep when the source's controls cannot be read, for a `bot_thread` record until every live process runs the migration that stores the rule, and for one whose rule has prefixes while the source's own sync state cannot be read or holds no channel map, or the source is a mirrored one that names no mirror. |
   | `linear`, `channel_change`     | remove: the record was written when the document's team, or the team its issue moved into, is private or no longer seen by the key, or when its customer requests left a namespace that is no longer restricted; a later full listing writes the document again if the source may read it by then.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
   | `gdrive`, `credential_revoked` | a shared source's, whose turns run the refused-token clock: cancel once the registration that wrote the record is active, its clock cleared and a turn ended ok after the record (`last_ok_at`); remove when the source is gone, removed or stopped, still refused, or a later registration of the name; keep when the source's sync state cannot be read. A worker or connected Drive source's record is judged by `*`.                                                                                                                                                                                                                                                                                                                                                                                                                       |
   | `*`, `credential_revoked`      | remove, unless the registration that wrote it read its upstream again after the record (a worker's turn ended without an error), which cancels; a newer row (a pause, a discovery switch) or a later registration of the same name removes it. A rolling source's revocation purge wrote it. The Slack evaluator answers for a Slack source.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
   | `*`, `source_removed`          | remove: the source was removed, with its documents for good or, for a rolling source, by its removal's revocation purge, whose terms keep no copy.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |

   A mirror holds no registry row, so the `credential_revoked` and `excluded_author`
   records of a mirror are judged by the source's row and controls in the namespace the
   mirror serves, the row naming the mirror. The Slack evaluators read the revoked-token
   clock from the source's namespace row, and the channel names from the source's own
   sync state, which a mirrored source keeps under the mirror and its id.

2. A restorable remove retires only what the sync worker wrote: a head that carries the
   source's tag, was written by the sync and is older than the deferral. A head a person
   rewrote, a deleted head, or one the sync wrote again after the deferral is cancelled. The retirement is a
   bulk delete with a `knowledge.delete` audit row, and the documents stay restorable for
   89 days.
3. A privacy remove tombstones the live head through the privacy removal, which purges
   every version; a deleted head is marked removed for the purge, and its record holds
   that head's version when the head carries the document the record names
   ([removal records](decision-lineage.md#removal-records)). Right before it removes
   a group's records, after the page's cancels and retirements, the leg reads the row of
   the group's source again and asks the group's evaluator again about those records. It
   removes the records both answers remove; a record the second answer does not remove
   stays deferred and its namespace is walked again next round. A second read that fails
   ends the namespace's release as a failed statement does. The second answer costs a
   group with a record to remove one read of the row and the evaluator's own reads again.
4. A hold placed between the read and the delete keeps the record deferred. Unreadable
   holds run nothing in that namespace.
5. Under the Postgres authority, before the leg cancels a record or marks one removed
   whose document is not live, it asks, in the read a list delete uses, whether the
   record's address has a head above the row it read, or a head and no row. With one,
   the namespace's release fails with 409 (`HeadUnpublished`, or `HeadMoved` for a
   head a write committed since that read) as a failed statement does, those records
   stay `deferred`, and the namespace is walked again next round ([storage
   authority](storage-authority.md#knowledge-documents)).

A namespace's 1,000 records take two bulk deletes of 500, about two seconds on a
250,000-document namespace, so a release that lets 200,000 documents go runs in about 200
passes, under two hours. A namespace whose holds can't be read, whose delete a sync turn
or an upload keeps busy, or whose statement fails is walked again next round, and the
others go on. Only a failed statement is noted on the pass as a failure, including one
refused because a pool is busy or ClickHouse is short of memory.

A pass reads up to 50 namespaces: those whose records or holds changed since the last
round first, in digest order and resumed where the last pass stopped, with at least 10
slots for the others, so a namespace that did not change is still reached. The cursor
holds no per-namespace state and stays under 100 characters. A mirror's key is answered
with the newest hold version of its namespace, so a release there walks the mirror within
a round. The leg also deletes the older versions of released holds
an erasure scrubbed, which keep the matter and its subjects until then.

`would_run` reads the same records. `deferred_deletions` counts, by cause, the records the
change lets go whose cause has an evaluator; `still_held` counts, per other active hold,
those it keeps; `decisions_*` count the decisions mined only from the first 1,000 of them.
`preview_sha256` covers each group's count and a digest of its addresses, so a record
added or swapped after the preview makes the confirm stale. A `would_run` that withholds
its counts ([counts and labels](#counts-and-labels)) reads none of these records.

## Revocation purges

A legal hold outranks the purge of a rolling source whose credential was revoked
([revocation of a rolling source](source-governance.md#revocation-of-a-rolling-source)): a
held copy gets a `deferred` record of cause `credential_revoked` naming its holds, and the
stored receipt lists those holds, which only a caller with no principal whose read is not
narrowed to an audience reads. The `("*", "credential_revoked")` evaluator deletes the copy
for good at the release, unless the registration that wrote it read its upstream again
after the record: a turn of its worker ended without an error, with its access standing. A
newer registry row is no such evidence, as a pause or a discovery switch writes one too,
and a connected source is never active again. A record in a mirror is judged by the
registry row of the namespace the mirror serves, as the mirror holds none, so the Slack
evaluator still answers for a mirrored Slack source, and the
`("gdrive", "credential_revoked")` evaluator for a shared Drive source, which cancels once
the source's token passes again and a turn ended ok after the record. A removed rolling
source's held copy has a record of cause `source_removed`, deleted for good at the release
whatever the source's kind. Once the release has deleted a copy, the revocation leg's next
pass deletes the read receipts filed for it while the hold kept it, as the purge did for
the copies it reached, and a failed delete is run again by the pass after.

Placing or updating a hold whose targets name a rolling source answers a warning for each
such source, in `warnings` and in the dialog:

> Hold H-7 covers rolling source 'notes'. Its copies stay past the terms bound, and a
> credential revocation's purge waits until the hold is released.

A source is rolling here as the revocation purge decides it
(`revocation_purge.rolling_ids`): a native source whose sync writes its copies under a
window is rolling without a read, whatever its card computes, and the other named sources'
modes are read together, one statement each for their cards and sync states. A failed read
of the sources or of their modes answers no warning and is noted in `degraded`. A hold's
`conflicts.revocation_purge` counts the deferred records of cause `credential_revoked` its
targets cover, shown to the hold's namespace admins as the other conflicts are. A source
target counts the records in the hold's namespace, and those in the namespace's mirror
only for a caller with no principal whose read is not narrowed to an audience
(`context.reads_every_copy`): each mirror copy is read through its own access list, so
for any other caller, a namespace admin included, the count would move with a copy they
may not read. A document target is counted at its own address, so a place or update dry
run counts a deferral no active hold names yet.

## Why a hold refuses a table TTL

A table TTL deletes rows by age inside ClickHouse, and no TTL expression can read a hold.
So a hold can't coexist with a TTL that reaches documents or chunks:

- `LOOM_RETENTION_DOCUMENTS_DAYS` or `LOOM_RETENTION_CHUNKS_DAYS` set on the deployment:
  `place` answers `BAD_CONFIG`, `detail.reason` `table_ttl`, `detail.ttl` `deployment`.
  The operator unsets them first. Nothing refuses setting them once a hold is placed, since
  a deployment setting is read at boot: the operator leaves them unset while holds are in
  use ([configuration](../reference/configuration.md#retention)).
- A namespace's `retention_days`, where it reaches `loom.documents` or `loom.chunks`
  (`server.storage.retention_overrides.namespace_retention_applies`): `place` answers
  `table_ttl` with `detail.ttl` `namespace`, and `namespace.register` refuses to turn it
  on or change it while a hold of the namespace is active. Both checks run under the
  namespace's directory row, so a placement and a retention change can't pass each other.
- `org.set_retention` needs no check: an org default exists only under the Postgres memory
  authority, where a retention reaches neither table
  (`tests/unit/test_legal_hold_ops.py::test_an_org_default_never_reaches_documents_or_chunks`).

A source's own retention is not a table TTL, and is the setting to use beside holds.

## Who sees a hold

Every hold op needs the admin role on the hold's namespace. `knowledge.get`,
`knowledge.list`, `knowledge.source.list` and `knowledge.source.inspect` add `on_hold`,
`hold_ids` and, for a source, `documents_on_hold` to a namespace admin's answer, and leave
them out of anyone else's. The holds a source's revocation purge names
(`revocation.hold_ids`) follow the same rule, and go only to a request that reads every copy
besides
([revocation of a rolling source](source-governance.md#revocation-of-a-rolling-source)). A
read [narrowed to an audience](sharing.md#reading-for-an-audience) carries none of them, nor a
source's `deferred_deletions` or the holds its revocation purge names, whoever the caller
and the audience are, as the hold ops answer no such request. In any other answer to an
admin, a held document's `knowledge.list` row carries `on_hold` and `hold_ids` whatever
`fields` the call names; a `knowledge.get` that names `fields` answers them only when it
names them. A writer whose delete is refused learns that a namespace admin preserves the
document, and nothing about the matter. A caller whose request is narrowed to an audience
learns the same and no more, an admin included. A hold's answers name a document by its
address and, where the request reads every [field class](sharing.md#field-classes) of the
hold's namespace, by its title; elsewhere a titled document's `title` reads `masked`, in
the targets and in the document list, and every state and address is answered as to any
admin.

### Counts and labels

A hold's counts are the record of what it preserves, so they cover every document of its
scope: a copy under a [removal](labels.md) and a document in the derived shadow too. A hold
op answers them only to a caller whose label scope keeps every row of the namespace and
of its shadow (`label_scope.keeps_every_row`): no removal hides a row of the namespace
from them, and no label of the shadow is unread, capped or judged per item. To any other
admin, `place`, `update`, `release`, `list` and `get` answer the hold with
`counts_withheld: true` and every count null: `documents`, each target's
`coverage[].documents`, `deferred_deletions`, `waiting_erasures` and `conflicts`, and in
`would_run` `deferred_deletions`, `decisions_*`, `erasures`, `still_held`,
`documents_let_go` and `let_go_kept`. The statements that would count them for the
answer are not run; those that count a placement's or a change's audit row run as private
work (below). The decision is made from the label state alone, before any count is read,
so the answer does not depend on whether a hidden document is held.

The label state names the sets this process loaded, so it cannot vouch for a shadow
document stored under a set it has not loaded yet, or under one no longer stored. The
statements that count the shadow's waiting documents (`waiting_erasure_counts`,
`would_run_erasures`) therefore take the caller's scope too, and count a shadow
document only where the caller is served its head (`_served_waits`): a caller whose
counts are whole is answered no row they cannot read either. A request with no caller (a
worker, auth off) has no reader to hide a row from, as `keeps_every_row` reasons, and
counts every waiting document; its plain scope reads no shadow set, so judging its rows
by it would leave out every shadow document and let a release skip its confirm.

A withheld `would_run` always needs `confirm`: its `preview_sha256` binds the hold and
the targets the change removes, with no count, so the confirm goes stale only when those
change. What a caller reads in a hold's answers is judged with their own label scope: the
document list of `get` (`documents_page` takes the caller's removal condition) and a
document target's title (`page_document_presence`), so a document they cannot read is
neither listed nor titled. For a caller whose counts are withheld, in an org that may
hold a labelled row, a deleted head is also judged by its rows under the namespace and
its derived shadow. A labelled write over a document of the namespace stores it in the
shadow and leaves a tombstone under the namespace that carries no label: the tombstone
of a document moved under a set the caller does not read is neither listed by `get` nor
counted (`documents.deleted_heads_and`), and a document target at its address answers as
an address that holds nothing, with no title (`documents.label_hidden` with
`deleted_heads`). A person's kept version the caller does not read hides nothing: a
shared document deleted beside it is listed and titled as a deleted document. The labels
of the document targets are read under both names whatever the addresses hold, the
namespaces of a `list` page side by side (up to eight at once), and the page and the
counts read, in their one statement, the shadow's rows at the addresses of the
namespace's deleted rows. A caller whose counts are answered reads every set of the
shadow, and a request with no caller has no reader to hide a row from: neither sends such
a read. A label read that fails refuses a dry run, a `get` and a `list`. A placement, an
update or a release that stored its change answers instead, each document target it was
to judge with a `null` title, and `degraded` names `hold_titles_unread`: under it, a
`null` title means the title was not read, not that the address holds nothing. The
answer's other reads after the write refuse it when they fail.

An erasure's hold fields count the documents it skipped wherever they sit, and an
erasure reaches namespaces its scope does not name: a user's erasure every namespace, a
namespace erasure's label reach the rows of other namespaces labelled with an erased
name, a person erasure its mirrors and the namespaces its preview searched. Where they
sit is what a hidden document would tell, so no namespace's label scope can vouch for
them before they are read, and the org's label state decides. In an org that may hold a
labelled row, or whose label state cannot be read
(`label_scope.may_hold_labelled_rows`), `erasure.request`, `erasure.status` and
`erasure.list` answer a caller with a principal no `held_skipped` and no
`waiting_on_holds`, and `hold_counts_withheld: true` (`hold_waits.hold_counts_withheld`).
No wait row is read for them: the fields come from the erasure's scope and the caller's
access alone, for an org-wide caller on every erasure and for any other on one whose
scope names a namespace whose holds it reads, with `holds_partial`. In any other org the
receipt's own rule decides
([counts withheld](../features/memory/retention-and-erasure.md#counts-withheld)): a
caller with a principal reads a namespace, namespace-list or user erasure's holds named
without a count, unless the receipt tells an org admin the erased namespaces' counts, and
a person erasure's counted. A request with no caller counts every held document. Either way the erasure keeps every held document and finishes it once its
hold is released.

`knowledge.source.list` and `knowledge.source.inspect` count `documents_on_hold` over the
documents the caller is served (`on_hold_by_source` takes the caller's removal
condition, and the shadow's judgement of a deleted head for a caller who may not read
every row of the namespace and its shadow). A source's `deferred_deletions` counts the
deferred records of every document, so a caller whose labels may hide a document of the
namespace gets none, and `hold_counts_withheld: true`.

A hold op's audit row is the record of what a placement covered and of what a change let
run, so its subject records its counts over every document they cover, whoever sent the
op: a placement's `documents`, and an update's or a release's `would_run.documents` (the
deferred records it lets run) and `would_run.erasures` (the erasures whose waiting
documents it lets finish, a shadow's document counted whatever its label). The row takes
the answer's counts where the answer counted them so. Otherwise the op counts them again
as private work (`ch.uncounted_in_request`), which no `Server-Timing` part or ledger
figure counts, so the request's figures do not move with a document the caller cannot read
(`_record_coverage`, `_record_run`): every count for a caller whose counts are withheld,
and the erasures count for a caller in an org that may hold a labelled row, whose answer
counts a shadow's document only where they are served its head. An applied op runs that
count under its lease before it writes the hold, a change once its confirm binds, so a
count that fails refuses the op with nothing written; a dry run takes no lease and counts
it beside its answer. An applied change takes its counts under the lease either way, so
its row records what ran.

Every reader of the namespace's audit lists the row, so each count is cut for its reader
when the row is read (`served_counts.audit_counts_shown`,
`failure_reason.caller_audit_subject`). `audit.list`, `erasure.export` and the evidence
pack, which reads through `audit.list`, serve the counts over the namespace's documents to
a reader whose label scope keeps every row of the namespace and of its shadow
(`keeps_every_row`, for the namespace the row is filed under). They serve the erasures
count to such a reader only in an org that may hold no labelled row
(`label_scope.may_hold_labelled_rows` false): the row names no document, so a shadow
document under a set the reader's label state has not loaded, or no longer stores, cannot
be left out of the count when it is read, as the hold's answer leaves it out. A request
with no caller (auth off, a host command) reads every count. Any other reader reads each
count it is not served as null, with `counts_withheld: true` beside them, never as a part
of a count, and `audit.list` answers the row with `row_hash` `''`. The cut reads the
reader's label state alone, never the row; a label state that cannot be read withholds
every count and marks the answer the server's. A count dates from the row's write and is
judged by the reader's label state when the row is read, as a copy rule run's counts are.
A namespace snapshot's audit tail leaves the counts out for every caller, auth off
included, since the file leaves the server. A count a row stores as null reads null for
every reader. A subject that is no JSON object, which no op writes, is withheld whole, and
a `would_run` that is no object reads null beside `counts_withheld: true` for every
reader.

An org that may hold a labelled row, or whose label state cannot be read, also holds the
hold ops' store figures back from `Server-Timing` and the request ledger before their
first statement (`request_work.withhold_store_parts`), since their reads cover rows the
caller may not read.

A namespace admin's labels can hide a document of the namespace: one whose head carries a
removal entry the admin does not hold ([labels](labels.md#reading-labelled-rows)). For an
admin whose labels may hide a row of the namespace, a document in `targets` or
`add_targets` is held as every address it may name a document by: the value as typed,
then its other forms (a web link without its query, a Docs or Drive file's `/edit` and
`/view` forms, a Slack message link's thread and channel-day in each Slack workspace of
the namespace), among which is any address it resolves to. They come from the text and
the namespace's Slack workspaces alone, so no document is read to take them: a copy at
any form is held whether or not the admin reads it, and no document target is refused.
One link can so answer several document targets, and adding a value the hold names adds
the forms of it the hold lacks. A value in `remove_targets` or get's `if_removed` that the
hold names is that target alone, as for any admin, so removing a link's text keeps its
other forms. Another value names each of its forms that is a target of the hold, less any
form a target the removal keeps also gives: two links in one channel-day keep that day
held while either stays. A value that names none of them is refused as `unknown_target`.
When another admin changed the hold between an update's first pass and its lease, the
update takes its removal again from the stored hold, whoever the caller: a value added
meanwhile is then that target alone, and a link added meanwhile keeps the forms it shares
with a narrowed caller's removal, whose confirm, bound to the targets removed, then
answers `preview_stale`. Only an admin whose labels hide no row of the namespace has a
link held as the one address it resolves to, and is refused a value that names no
document with `unknown_document`, the answer a mistyped address gets. Such an admin is
still not served a document a labelled write moved into the derived shadow under a set
they do not read, so its address, where the move left a tombstone, holds nothing for
them: a value at it is refused as one at an empty address, and a link moves on to its
next form, in a placement, an added or removed target and get's `if_removed` alike
(`_Counted.judged`, `sources.judged_document_addresses`). Another person's kept version
they do not read hides nothing: a shared document deleted beside it is held as a
deleted document. In an org that may hold a labelled row, each form of each document
value is so judged under the namespace and its shadow whatever the addresses hold, and
an admin who reads the set is held the address as before. An admin who reads every set
of the shadow, an org that holds no labelled row and a request with no caller send no
label read. An admin whose scope cannot tell which rows of the shadow they read has each
document value taken as every form, no document read, as an admin whose labels hide a
row of the namespace does (`_Counted.narrowed`): a hold errs toward holding more. Such
a scope lacks a set the admin may read (`label_scope.sets_unvouched`): its label sets or
a grant one names could not be read (`shadows_unread`), or a set that carries items was
refused with an item check unread or unverified (`items_unchecked`) or past the bound on
what the request checks (`items_past_bound`); or a capped shadow's term binds only the
set ids the loader read. Their titles, `get`'s page and the counts are still judged
under that scope, which serves them fewer rows. An admin whose labels may hide a row of
the namespace is answered every count null ([counts and labels](#counts-and-labels)), and
a document target's title as they are served its head, so a copy they cannot read answers
as an address that holds nothing.

`knowledge.legal_hold.list` with `namespaces: ["*"]` lists the holds of every namespace of
the org that the caller may read. It needs an org admin signed in itself or a platform
admin, reads the visible namespaces before its `LIMIT`, and answers `partial` when
restricted namespaces, repositories its reach does not cover or collections were left
out. When the server can't tell which namespaces the caller may read, it refuses with
`AUTH_INSUFFICIENT`, `detail.reason` `classification_unavailable`.

MCP lists `place`, `list` and `get`, and hides `update` and `release`: a release lets
deferred deletions run, and a person decides that on the Holds and erasures page or with
`loom holds`.

## Changing and releasing

`update` adds or removes targets or rewrites the matter; `release` ends the hold. Both
answer `would_run`, what the change lets run: `documents_let_go`, the documents the hold
stops preserving, and `let_go_kept`, those another active hold still preserves. When
something waits on the hold, a dry run answers `would_run.preview_sha256`, and the change
applies only with `confirm` set to the hold id and that hash; a different answer under the
lease is 409 `PRECONDITION_FAILED`, `detail.reason` `preview_stale`, and the caller
previews again. When nothing waits, the change applies at once; a change whose counts
are withheld ([counts and labels](#counts-and-labels)) always waits for `confirm`.

## Why placement waits for every server

A hold is only as strong as the oldest server still running: a server that predates holds
deletes a held document without asking, and one whose erasure steps predate them erases
it. So placement opens only once every server runs a build in which every deleting path,
erasures included, honours holds: `place_ready()` is `machines.fleet_at` at
`HOLD_WAITS_MIGRATION`, the migration of the erasure's waits. `list` answers which state
applies in `placement`: `rolling_out` (some server is older; `place`, and `update` with
`add_targets`, answer 503 `OVERLOADED`, `detail.reason` `holds_not_ready`) or `open`. A
server of an older release that cannot place holds answers `not_in_release` there, and
409 `PRECONDITION_FAILED` `holds_not_in_release` to a placement.

A hold that names a mirrored source or a repository waits longer: a server that does not
project a namespace's holds onto its mirror retires a held mirrored copy, and one that
does not know the `repository` kind reads the hold as unreadable. So `place`, and
`update` adding such a target, answer 503 `OVERLOADED`, `detail.reason`
`rollout_incomplete`, until every server is at `HOLD_TARGETS_MIGRATION` (migration
`273_legal_hold_targets.sql`, which changes no table;
[rule 488](rolling-upgrades.md#the-rules)). A dry run is answered at once. A target a
server can already keep, a served source or a document, is not gated.

## Rolling upgrades

The table is migration `244_legal_holds.sql`. A build without it never reads the table.
`update` without `add_targets` and `release` answer 503 `OVERLOADED` until every server is
at that migration (`machines.fleet_at`). The erasure's waits are migration
`253_erasure_hold_waits.sql`, which placement and the erasure request gate wait for. A
rollback below either leaves rows nothing reads and documents deletable, so release holds
before rolling back. Before `273_legal_hold_targets.sql` no hold names a mirrored source
or a repository, so every statement reads what the build before it reads; release such
holds before rolling back below it. A build that reads no hold for a derived shadow
deletes a held shadow document as it always did, so during an upgrade a shadow's
documents are kept only by the newer build's reads. A build that withholds a hold's
counts from a caller whose labels may hide a document answers them null where the build
before it answers them whole, and its `preview_sha256` for that caller binds no count, so
a dry run on one build and a confirm on the other is stale and is previewed again. The
rules are in [rolling upgrades](rolling-upgrades.md).

## A restore

Under the Postgres authority every hold write also records its row in Postgres
`loom.legal_holds` (`147_legal_holds.sql`, `server/knowledge/store/pg_legal_holds.py`): one
row per `(org, namespace, hold_no)` with the columns of the hold's newest ClickHouse row.
A place, an update, a release, the erasure's mark and the erasure's scrub each insert the
ClickHouse row and then upsert the record, which keeps the row with the higher version,
and answer success only after both. The record therefore never holds a change ClickHouse
did not take. A record write that fails fails the call and the ClickHouse row stays: the
next pass of the release leg records the stored row, and the repeat of an `update` that
changes nothing, or of a `release` of a released hold, records it at once. The repeat of
an `update` that removed a target is refused, the removal being stored. A `place` whose
record write failed has placed its hold: the repeat places a second hold, and the first
is recorded by the release leg's next pass. Each pass of the release leg first records
the newest ClickHouse row of every hold the record lacks or holds at an older version
(`record_behind`), so a released hold's record is scrubbed by the next pass at the
latest; the upsert writes nothing over a row of the same or a newer version, and nothing
for an org whose deletion has left its stop wait. The matter name, the subjects and the
targets are stored as JSON text, which holds any string ClickHouse stores, so no hold
write is refused for its text. The namespace erasure scrubs a released hold's record with
its ClickHouse row, an org's deletion deletes the org's rows, and no request reads the
record: every hold read stays on ClickHouse.

The first boot under the Postgres authority records the holds ClickHouse holds (the
one-time step `heads_copied:legal_holds`, `server/knowledge/app/legal_holds_boot.py`),
leaving out an org whose deletion has passed its Postgres batches. A hold of an org or
namespace whose name Postgres cannot store (a NUL or a lone surrogate in it) is left out
by that step, by the reconcile after a Postgres restore and by the release leg, each with
an error line that names it, as the registry's copy leaves out such a namespace; the
release leg, which runs every pass, writes the line once a process for each hold. Such a
hold has no record: every read of it stays on ClickHouse, and a reconcile writes nothing
for it.

`loom reconcile` brings the holds of the store that was restored up to the other store's
before it runs any erasure again, in one direction:

- After a ClickHouse restore it inserts into ClickHouse each recorded row ClickHouse lacks
  or holds at an older version, as recorded, version included. A hold placed after the
  restore point is active with its targets, one released after it is released, and one
  changed after it has its newer targets. The older versions the restore brought back stay
  as any change leaves them; those of a hold released scrubbed are deleted by the release
  leg's next pass, or by the replay of its namespace's erasure. The insert copies rows
  from one store to the other and writes no governance record: a hold write journals its
  change when it is made ([governance journal](governance-journal.md#the-guard)).
- After a Postgres restore it records each hold's newest ClickHouse row the record lacks
  or holds at an older version. A hold of an org whose deletion has left its stop wait is
  not among them: the upsert writes nothing for that org, so the step and its dry run
  neither count nor list the hold as one to record, and the release leg's levelling
  leaves it out the same way.

The store that was not restored is not written, and no hold moves back to an older
version. The dry run lists each hold it would write, and a failure of the step stops the
reconcile before any erasure
([backup and recovery](../operations/backup-and-recovery.md#restoring-one-store)).

Under the ClickHouse authority there is one store and no record: a ClickHouse restore
returns the holds to the backup's time, and an administrator places and releases again
what changed since, before any worker or deleting request runs.

## Erasures and legal holds

An erasure never deletes a document a hold covers. Every step of an erasure that deletes
a document's rows (`DOCUMENT_STEPS`: Postgres knowledge rows, chunks, chunk terms, the
document index, documents and their originals, living documents with their marks and
links, document drafts, discussion turns), and the step that rewrites a user's name on
other writers' documents, runs beside the holds of its scope
(`beside_holds`), for a namespace, a list of namespaces and a user alike, and the census
leaves what the holds keep out of its counts. The erasure completes; the documents it
skipped wait for their holds, and the release leg erases them once no hold keeps them.
The step that records them (`erasure_hold_waits.record`) runs at every run of the saga,
whatever its checkpoint names: a step that runs again beside a hold placed since the last
run skips a document, and the step writes its `waiting` row. A replay after a restore
(`loom reconcile`) runs the same steps beside the holds `loom.legal_holds` has then,
which the reconcile has first brought up to date ([a restore](#a-restore)).
After a ClickHouse restore the replay also reads, at each of those steps but the one of
the index and at its
record, the heads of its scope that Postgres holds and its erasure covered
(`steps_held.covered_heads`), by the head's own times and whatever holds are active: for
a user's scope the heads the user wrote, last committed up to the second the erasure
completed in or with a text written up to it, and for a namespace's scope or a list's
the namespaces' heads last committed up to that second, or first committed up to it with
a text written up to it. It reads them in an org whose record of the holds has a hold
placed up to that second and not released more than a second before the erasure was
requested, of any namespace, and reads none in an org with
no such hold. The read runs on a Postgres session of its own, with no statement timeout.
Each such head is a held document of the replay, whose restored rows and
originals stay: the namespace of the head is read as a held namespace, and of its
originals only those the erasable documents name go.
The record writes its `waiting` row with the holds that cover it, none
when no hold does. Where ClickHouse stores the head's version, restored or published
again by the reconcile, the release leg erases the document on its first pass that finds
no active hold on it. A head whose text was written after that second is none of them.
A head of the scope committed after the erasure's last count of its heads and up to the end
of the second it completed in, in an org with such a hold, is one of them: it gets its
`waiting` row, and the release leg erases it.
After a ClickHouse restore the replay runs the step `erasure_hold_waits.record` last, and its
completed row names the step. The rows it writes carry the reference of the entry it runs,
and an entry read from the Postgres ledger or made from the journal holds none.
Every head committed since the restore point is owed to
ClickHouse again by then, so of the held heads a delivery still owes the step takes
those the erasure covered, read from the head's own times. For any scope that is a head
last committed (`committed_at` of `loom.knowledge_heads`) up to the second the erasure
completed in.
For a user's scope it is also a head the user wrote whose text was written up to that
second (`ingested_at` of its row), and another writer's head that names the user in a
person column (`PERSON_COLUMNS`) with a name set up to that second. For a namespace's
scope or a list's it is also a head first committed in its namespace up to that second
(`first_committed_at`, which the head's insert sets and no commit changes) whose text was
written up to it. The three rules compare times two clocks stamp, a head's commit times
by Postgres and the erasure's completion and a row's text and name times by the servers,
and assume the two agree within the second: with the Postgres clock behind, the step
records a head committed after the erasure, and with it ahead, it leaves out a
namespace's kept head. A commit that stores no new text (a metadata edit with or without
`reindex`, a write that sends the text the document holds with no new original,
`loom rechunk`, a
protection, a retag, a recheck, the restore of a deleted document) carries the writer,
the text's time and the time of each name it does not set from the row it replaces, so
a kept document the user wrote, or any of a namespace's, is recorded however often such
a commit followed. A head whose text was written after that second gets no row, at an
address the erasure kept too: a document first written after the erasure, a text the
user wrote after it over their own document or another writer's, whatever name of the
user the head carries from before, and a revision published from a draft after it,
which takes the time of its publish. A head that names the user only since after
that second gets none, and for a namespace a document moved in after the erasure gets
none: it keeps the time of its text and has a later first commit. Such a document stays
after its hold is released, until an erasure requested after the release reaches it.
Another writer's head that names the user since before is recorded whenever its text
was written, and the release leg stands `<erased>` in for the name and leaves the text.
Another writer's head that does not name the user is recorded, whatever its times, where
ClickHouse stores a row of the user's at its address, or Postgres a delivery not yet
settled that the user wrote or that names the user: the release erases the user's
rows there and leaves the head.
The cases with no row are for addresses the restored ClickHouse does not list. A
document it lists is recorded whatever its head's times, and the release then erases at
that address what the release of the scope erases there, a text written after the
erasure included. A head
stored before the `first_committed_at` column reads the time the column was added, and
a head `loom authority migrate` copied reads the time of its copy, so for a namespace
erasure completed before that time the step takes the heads last committed up to the
erasure's second. After a Postgres restore it writes no wait row, since ClickHouse has
them, and reads them to keep the held documents the erasure waits on (the filter by
address, below), so a held head the record left out after a ClickHouse restore is not
among them. A mirror is a held namespace while its namespace has an active hold,
and its held documents are the copies its namespace's source targets cover. So is a
derived shadow, whose held documents are those any target of its namespace's holds
covers.

A user's documents are those with a row of the user in any document table: rows the user
wrote, drafts the user wrote, decided or authorized, and document versions of any writer
that name the user as publisher, protector or hidden-passage reviewer.
A held document with a stored version that names an original of the user's upload
records (`loom.blob_uploads`, or under the Postgres authority `loom.document_uploaders`)
is a held document of the user's scope too, whoever wrote it: it stands for the record
the hold keeps. So is, in an erasure's own run, a held head committed in Postgres and
not yet published that names such an original, or at whose address a version stored or
not yet settled names one.
A held document
of another writer that both stores name the user on keeps the name in both while its
hold is in force. Where a run of the erasure recorded a wait for it, the release blanks
the name. Where the erasure holds no wait for it,
`loom erasure-re-verify --completed-since` with `--resume`, run after the release,
counts it and rewrites the name ([erasure](../operations/maintenance.md#erasure)). The
code ingest pass copies no setting to the document a file gets under a new repository id
from a repository's document that was under legal hold when the pass read the
namespace's holds, or from one whose erasure a released hold still owes (a `waiting` row
of `loom.erasure_hold_waits`), so a name the hold keeps stays at the held address, where
the release blanks it. `knowledge.move` leaves a document where it is while a `waiting`
row names its address or the address it would take in the namespace it goes to,
answering `erased` unless a hold refuses the call first (423): the release leg runs the
erasure at the waiting address alone, so a copy moved away would keep what the leg
rewrites there, and a document moved in would be deleted with what the leg deletes. The
move reads the waiting rows where it reads the erasure ledger
([knowledge move](failure-and-recovery.md#knowledge-move)), and goes through once the
leg has written the row `done`. An instance export refuses while a `waiting` row, or a
removal the hold deferred (a `deferred` row of `loom.document_removals`), names a
document of a namespace it exports: the target would keep what the erasure or the removal
deletes or rewrites once it runs, the document where the bundle carries it and the
decisions the extractor took from it in any case
([moving orgs](../operations/consolidation.md#procedure)).

**The filter.** A mutation binds no subquery, so the held documents reach a statement as
bound lists of hashes (`server/erasure/domain/held_scope.py`): a document by
`cityHash64(namespace, source_uri)`, a row an item owns (a link or an alias) by
`cityHash64(namespace, owner_uri)` over the same hashes, a chunk version by its
`version_id` (chunk-term posting rows store no address), an original by
`(namespace, sha)`. `DOC_FILTER_KINDS`
names the kind of each document table; `DOC_FILTER_EXEMPT` names the census tables with a
`source_uri` or `owner_uri` column that the filter leaves alone and why
(`tests/unit/test_doc_filter_coverage.py` keeps both complete). Every statement of a
document step, `count_then_mutate` and the explicit reads and deletes alike, appends the
filter of its block (`doc_filter_sql`). A filter has three modes:

| Mode      | When                                                                                                                                                                   | A statement keeps                                     |
| --------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| `exclude` | the held lists fit four bound parameters each (about 10,000 held documents)                                                                                            | every row but the held documents'                     |
| `outside` | they do not: the step's first run                                                                                                                                      | every row outside the held namespaces                 |
| `include` | then a page at a time of a user's erasable originals, with no document, and of a held namespace's erasable documents; and the release runner's documents once released | only the rows of the documents and originals it names |

Under `include` a table that holds no document of its own (rules, decision lineage,
configuration) is left alone: a page erases its documents, never the namespace's other
rows, which the `outside` run already erased.

Each `include` page lists its documents from every table that can name one
(`ADDRESS_TABLES` in `server/erasure/store/steps_held.py`), and reads each table's rows
of the held namespaces whole: its cursor is a `(namespace, address)` tuple comparison,
which ClickHouse's key analysis does not use. A run over N erasable documents therefore
reads those rows about N / 10,000 times. `loom.link_target_checks` is among the tables,
keyed as the source-asserted links are, so it adds about as many rows to each page as
the namespaces' `loom.item_links` rows.

The Postgres statements of a user's name rewrite, in the replay after a Postgres restore
and in `loom erasure-re-verify --completed-since`, and of that replay's two document
steps leave held documents out by address (`HeldScope.by_address`), however many they
are. The filter keeps the held addresses of the scope that a `waiting` row of the
erasure names: a run of the erasure records a wait for each held document its steps
skip. For the name rewrite it also keeps the held addresses where a version ClickHouse
stores still names the user with a name set before the rewrite's bound, with a row of
the erasure or without, whether ClickHouse lists the document as held or only a head
committed in Postgres and not yet published holds it (`held_documents_naming_before`:
the predicate of the count of named versions over the held addresses of the scope,
bound, one statement per 64 KiB of addresses). ClickHouse's side of the rewrite leaves
out every held document of the scope, so a held document both stores name the user on
keeps the name in both.
In `loom erasure-re-verify --completed-since` with `--resume` the two sides run beside
one read of the held scope, made before the first of them, which `held_by_address` and
`beside_holds` take from their caller, and the count of what is left runs under that
read's filter by address.
At every other held address the statement takes the head
as it takes a document outside the holds: an address the erasure erased with no hold on
it, one whose row reads `done`, and one no run of the erasure recorded a row for, a held
head the record after a ClickHouse restore left out among them. The two document steps
delete the restored head there, and the name rewrite puts `<erased>` in it.
`held_by_address` reads the rows by the erasure's id (`hold_waits.waiting_addresses`),
for every held address of the scope, and wait rows or versions that cannot be read fail
the caller as unreadable holds do. Such an `exclude` filter carries no key and no chunk version,
so it adds no predicate to a ClickHouse statement on documents. Of the two ClickHouse
reads those document steps send, the read of the scope's document ids for the deletion
evidence leaves the filter's addresses out (`documents_in_clickhouse`: in the statement
where a namespace's addresses fit four bound parameters, from each page it reads past
that), so no evidence names a document the filter keeps, and the read of a user's own
originals leaves out the held namespaces. The evidence names the versions ClickHouse
holds at every other address of the scope. For a user's scope the filter carries, of the
originals the held documents name, those the user's own upload records name, read with
the held scope. It is marked as one by address (`DocFilter.by_address`).

**Originals.** A user's erasure keeps an original, with the record of who uploaded it,
while a held document names it, whoever wrote the document: at a head committed in
Postgres and not yet published, or in any version ClickHouse stores at the held
document's address, the head or an older version whose row is still stored, whether
ClickHouse stores the held head or the document is held only through a head committed
in Postgres and not yet published. At the address of a held head not yet published it
also keeps an original that a delivery not yet settled there names, any writer's: a
version committed in Postgres that ClickHouse does not store yet. It erases
every other original of the user's
own in a held namespace as it does anywhere else, bytes, catalog row and upload record:
an original of a document no hold covers, replaced or not, and one no stored version
names. It reads them from the user's upload records and the stored versions of the
user's documents, less the kept ones (`_own_originals_sql`); where the held lists do not
fit one filter they run as pages of their own, before the pages of erasable documents,
while the rows that name them are stored. A page of erasable documents then carries, of
the originals its documents name, only erasable ones, and leaves out the address of a
held document whose head is committed in Postgres and not yet published: for a
namespace's scope every such head, for a user's scope one the user wrote or that names
the user, and any other writer's at whose address ClickHouse stores a row of the user's,
or Postgres a delivery not yet settled that the user wrote or that names the user.
A kept original has no wait row of its own: the rows of the held documents that name it
stand for it. Each held document with a stored version that names an original of the
user's upload records is a held document of the user's scope, whoever wrote it, and has
its wait row.
Once no hold keeps such a document, the release leg deletes the user's upload record of
each original a stored version of it names, unless a stored version of another document
under an active hold names the original, a held head not yet published names it, a
version stored or not yet settled at such a head's address names it, or a stored version
of another document the user wrote names it. Another document the user wrote is read
from the document versions ClickHouse stores and, before them, from the user's writes of
the namespace that are not a stored version yet: an unexpired upload, an open ingestion
job and, under the Postgres authority, a delivery not yet settled. An original one of
them names stays, with the user's upload record of it, its catalog row and its bytes.
For an open ingestion job these are the file it was uploaded with, the transcript it
reads and the artifact it stored.
The bytes and the catalog row go with the
record only where a user's erasure with no hold deletes them: where no other writer's
live document, unexpired upload or open job names them.
An open ingestion job of another writer names what the user's own does: the file it was
uploaded with, the transcript it reads and the artifact it stored.
The release leg
reads the held heads of the namespace not yet published before the stored versions: an
original one of them names stays, and a released document with such a head at its
address waits as one held again.
A released document with a delivery not yet settled at its address that names an
original or an artifact waits as one held again too: the pass after the delivery lands
reads the original from the version ClickHouse then stores.
A parked delivery is not settled, and no pass claims it again: it keeps the document's
wait row `waiting` until it is retried and lands or is deleted. The row shows as an
entry of the erasure's `waiting_on_holds`, with a null `hold_id` where no active hold
keeps the document, and `postgres.parked_knowledge_deliveries` of
`GET /v1/health?include=postgres` counts the delivery.
A record the release keeps, since a document that came under a hold after the erasure
names its original, a write of the user's not yet stored names it, or no stored version
of the released documents names it (the version merged away while the hold was active,
or the released document was removed before the leg ran), stays until the originals
sweep deletes the original with its upload records or the user's erasure is requested
again, which waits at a document still held and deletes the record with none.
The census counts a user's upload records in
a held namespace but those of
the kept originals, so a record the step left fails the erasure. Its counts of the
document tables leave out the documents ClickHouse lists as held: while a document is
held only through a head not yet published, the census counts the rows of the scope that
ClickHouse stores at its address, so the erasure fails, and its next run verifies it once
the head's delivery has landed. With no such row the erasure completes, with the wait
row of each such document of its scope.

Under the Postgres authority the records are rows of `loom.document_uploaders`, counted
by the same rule. Beside a hold `pg_document_catalog.delete` first erases whole, as
`documents.tombstone` does, the originals its own read finds erasable, and then deletes
their catalog rows and the records: one read of the kept originals decides an original's
bytes, catalog row and record, also when the stored versions changed since
`documents.tombstone` ran or a resume runs the step alone. Past one filter its run
outside the held namespaces deletes no record of a held namespace, and each page of
originals deletes its own. A replay after a Postgres restore deletes Postgres rows
alone, with no hold filter and beside a hold under the filter by address: ClickHouse
then holds what the user wrote after the erasure, so the step erases no original there
and stamps no document. Under the filter by address the replay of a user erasure keeps
the user's upload records of the originals the held documents name, as the erasure's own
run does, and the catalog rows of a held namespace.
A replay after a ClickHouse restore deletes no original's object, so a held document's
original stays as the bucket holds it.

The step and the census read the kept originals with one statement
(`originals_sql(held=True, stored=True)`), and the versions stored at the addresses of
the held heads not yet published with one more read, after a Postgres read of the
deliveries not yet settled at those addresses (`_stored_at`). Under the Postgres
authority each statement
on the user's upload records binds a list of its own:

| Statement                                           | Binds                                                                             | Takes or counts                                                                          |
| --------------------------------------------------- | --------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| the step's delete where the held lists fit a filter | the held namespaces and the erasable originals the step read                      | the records outside the held namespaces, and inside them those of the erasable originals |
| the step's delete past one filter                   | the held namespaces in its first run, then its own originals in each page of them | the records outside the held namespaces, then those of each page                         |
| a replay's delete under the filter by address       | the kept originals the user's upload records name                                 | every record but those of the originals bound                                            |
| the census count                                    | the kept originals the user's upload records name                                 | every record but those of the originals bound                                            |

The erasable originals are the user's own less the kept ones, as the step read them, so
in a run of the erasure a page takes, in a held namespace, the records of those
originals alone: a record of any other original that the user writes after that read
stays, whether a held document names the original or not. The list of the last two rows
is, of the kept originals, those of the held heads not yet published among them, the
ones the user's own upload records of the held namespaces name (`_held_uploads`). The
census reads the records and the kept originals anew, so it leaves out a record of a
kept original the user wrote while the step ran, and counts one of any other original:
the erasure then fails, and its next run runs the step again, which erases that original
and deletes the record. A replay runs with every server and worker stopped. For a user
with no upload record in a held namespace the census sends no read of the kept originals
for the Postgres count. The ClickHouse count of `loom.blob_uploads` leaves out the
records of the same kept originals: those the stored versions name by that statement,
and those the held heads not yet published name by a list the census reads from Postgres
before its counts and binds whole (`bind_held`). That list also holds the originals
the versions stored at those heads' addresses name, and those the deliveries not yet
settled there name. A
namespace's erasure keeps every original of a held namespace but those an erasable head
names and no held head does. It also keeps an original that the head ClickHouse stores
at the address of a held head not yet published names, or that a delivery not yet
settled there names, whether or not an erasable head names the same bytes.

Under the Postgres authority its `pg_document_catalog.delete` then deletes, in a held
namespace, the catalog row of each original whose bytes are gone and that no held head
names, with the upload records of that original, and the upload records whose original
has no catalog row. The documents that named an erased original are deleted by then, so
the step reads the stores, a page of the namespace's catalog at a time, and one rule
decides a row: it goes only when neither store holds bytes of its original and no held
head names it. ClickHouse answers which of the page's hashes `loom.document_blobs` holds
no bytes row of, one statement per 64 KiB of hashes. With a bucket, one range listing of
the namespace's prefix then answers which of those originals have an object, from the
first of them to the last: a page costs one listing and one more for each 1,000 objects
in that range, and none when ClickHouse holds the bytes of every row. A page with a row
whose bytes are gone then asks which of those originals a held head names
(`held_originals_among`): Postgres once, for the held heads committed and not yet
published, then ClickHouse for the heads it stores, with the hashes bound, one statement
per 64 KiB of hashes. The namespace's holds are read once for the walk, and holds or
heads that cannot be read fail the step. An original whose bytes stay keeps its catalog
row and its upload records: one a held document names, and one no head names. An
original a held head names keeps them whether a store holds its bytes or not. A row
naming an object the listing cannot reach stays and is not counted, since nothing shows
its bytes are gone: an object outside the configured bucket and prefix or outside the
prefix of its own original, or any object while no bucket is configured.

A page's rows are deleted in one transaction with the upload records of their originals:
a row only while its location and its write time are those the page read, and a record
only when it was written no later than its row. An original uploaded again after the
read keeps its row and its records. A record written no later than its row goes with
the row even when it belongs to another upload of the same bytes that is still storing
them: that upload then writes its catalog row with no upload record. An upload record
with no catalog row goes once it is older than `document_blob_min_age_seconds`, the
sweep's bound on the same records. A younger one may belong to an upload that is still
storing its bytes: it stays until a later erasure of the namespace or an erasure of its
uploader deletes it.

The census of a namespace scope counts the same rows in a held namespace, by the walk
the step deletes by and a page at a time: the catalog rows whose bytes are gone and that
no held head names, with their upload records, and the upload records with no catalog
row under the same age bound. The census fails an erasure while it counts such a row, and resuming the erasure
runs the step, which deletes it. A replay after a Postgres restore runs the same step on
the restored rows, under the filter by address.

**Links.** A link row (`loom.document_links`, `loom.document_link_targets`) belongs to the
page that declares it. A held page of the scope keeps its edges, and an edge of another
writer's held page that names an erased user's document keeps the name until the release
scrubs it. Two edges go although a hold keeps one end of them:

- An edge that an erased page declares to a held document goes with that page, so the
  held document loses that backlink.
- A namespace erasure scrubs the edges that pages of other namespaces declare to its
  documents, held pages included. The scope's holds are those of its own namespaces, and
  the edge names an address of the erased namespace. Keeping the edge would take a wait
  row in the other namespace and a census that counts across namespaces.

**Entity mention links.** A person's erasure (`entity.erase_person` in a user saga,
`speaker.entities` in a speaker saga) does not run beside the holds: it deletes the mention links
that name the person's entity records, a held document's included. Its plan is read from those
records, which the step deletes last, so a release leg would have nothing left to find the held
links by ([entity identity](entity-identity.md#erasure)). The held document and its text stay.

**The index.** No statement deletes a row of a document graph table (`loom.chunk_vectors`
and the three beside it) or of their build's staging table, `loom.chunk_vectors_staging`:
each is partitioned by namespace and carries an HNSW index. A held namespace's partitions
of them are dropped and the build refills them from the chunks the hold kept
(`rebuild_document_index`), with the index state kept; an unheld namespace's index is
dropped with its state as before. The census leaves out a held document's rows of each,
which a build may have refilled before it counts. A release runner asks for the index
rebuild when any of them holds a vector of its documents, and its residue counts none: the
rebuild drops them all, and the count after it reads them all. The runner reads the
staging table first and then the graph tables in one read, before its steps and, when
that read finds no vector, again after them. A build's fill statement that read the
documents' chunks before `chunks.supersede` deleted them can write their rows into the
staging table after the first read, and the build's swap would move them into a graph
table. The step `chunk_ivf.recentre`, which runs after `chunks.supersede`, waits out every
fill statement that may have read them before it deletes anything, the namespace's or,
for a user's runner, the org's, so the second read finds their rows in the staging table
or a graph table. Steps that fail, or a second read that fails, after a first read with
no vector ask for the rebuild unread: a label-reached erasure's rerun no longer finds the
documents, while the release leg leaves the page's rows waiting for a later run, which
reads the tables before its steps and after them as this one did.

**The waits.** The step `erasure_hold_waits.record`, before `verify.residue`, writes one
`waiting` row per held document of the scope in `loom.erasure_hold_waits`, with the holds
that cover it, the source its head names and the reference of its erasure's ledger row.
For a user's scope the held documents are those with a row of the user's and those that
name an original of the user's upload records, and both are counted below.
`erasure.request`, `erasure.status` and `erasure.list` answer an admin of the namespaces
`held_skipped`, the documents the erasure skipped, and `waiting_on_holds`, per hold the
documents not erased yet. A person erasure's derived documents (scope types
`speaker_derived` and `speaker_derived_scrub`) wait apart and count in neither
([speaker erasure](speaker-erasure.md#legal-holds-and-release)). A document counts under
the lowest active hold that keeps it now: through the source it recorded, its address, or
another `source:` tag of its head. Rows are counted in groups, and only a row that a hold
keeps by address or by another tag is read on its own. An entry's `hold_id` is null when
no active hold keeps its documents any more: their hold was released or the target
removed, and the release leg erases them on its next pass, except a document with a
delivery not yet settled at its address that names an original or an artifact: its row
waits until that delivery lands or is deleted, and a parked delivery lands only after a
retry. `holds_partial` says the scope reaches namespaces whose holds the caller may not
read, so both count only the others. In an org that may hold a labelled row a caller with
a principal is answered neither, with `hold_counts_withheld: true`
([counts and labels](#counts-and-labels)). `knowledge.legal_hold.get` answers
`waiting_erasures` on the hold, which names each erasure by its id and the reference its
waiting rows carry, and `waiting_erasure` on each document, which is that reference, else
the id; a release's `would_run.erasures` names the erasures it lets finish.

**The release.** The release leg (`hold_release.run_pass`) walks every namespace with a
waiting row too. `hold_waits.run_released` reads the waiting rows no active hold covers and
runs, per erasure and page, the erasure's release runner (`RELEASE_RUNNERS`, one per scope
type): the document steps again under the `include` filter of exactly those documents, their
namespace's removal from a `loom authority migrate` pre-copy under the ClickHouse authority
([authority migration](authority-migration.md)), then their residue per address
(`census.document_residue`). A user's runner carries in its filter each original a stored
version of its documents names, but one a stored version of another document under an
active hold names, one a held head not yet published names or a version stored or not yet
settled at such a head's address names, and one a stored version of another document the
user wrote names, and one a write of the user's in the namespace names that is not a
stored version yet (an unexpired upload, an open ingestion job, under the Postgres
authority a delivery not yet settled). An open ingestion job, the user's or another
writer's, names the file it was uploaded with, the transcript it reads and the artifact
it stored.
Under the filter it deletes the user's upload records of those
originals, and their bytes and catalog rows where no other writer's live document,
unexpired upload or open job names them.
A namespace's runner erases the originals the heads of its documents name and no other
head does.
Either runner leaves out a document with a delivery not yet settled at its address that
names an original or an artifact, as one held again: its row waits for the pass after the
delivery lands. A parked delivery keeps the row `waiting` until it is retried and lands or
is deleted: the entry shows under `waiting_on_holds` with a null `hold_id`, and
`postgres.parked_knowledge_deliveries` of `GET /v1/health?include=postgres` counts the
delivery. The index is rebuilt
once per call when any released document had vectors, before its steps or after them
("The index" above). The runners and the rebuild run inside
`journalled_by("erasure.request")`: the erasure's governance record covers what they delete,
as it covers its saga's steps. A page whose documents overflow one filter runs as two
halves, down to one document. A finished row is written `done`, with one
`erasure.hold_wait.finished` audit row (a keyed address hash, no user id); a document left, or a
runner that fails, stays `waiting` for the next pass. A stopped pass writes nothing more,
since another replica may hold the worker by then: the rows it finished stay `waiting`, and
the next pass runs them again, deleting nothing new and finding no residue, then writes them
`done` once. Done rows are deleted 90 days after they finished, every version at or below
the `done` one, never by TTL: a TTL could leave an older `waiting` version for `FINAL`.

**Requests and removals.** An `erasure.request` whose scope holds a held document waits
until every server runs `HOLD_WAITS_MIGRATION` (503 `OVERLOADED`), and an unreadable hold
refuses it with 503 `HOLDS_UNREADABLE`, with nothing recorded. A namespace a hold is
active on is never removed: `namespace.delete`, `collection.delete` and `code.repo.remove`
answer 423 `LEGAL_HOLD` naming the holds, read under the lock a placement writes under;
`code.repo.remove` keeps a namespace a hold lands on during the removal
(`namespace_under_legal_hold`), `tracker.source.remove` keeps and names held namespaces
(`namespaces_under_legal_hold`), and `namespace_gc` skips them.

## Holds on content shards

Under the Postgres authority a namespace's documents may live on [content
shards](content-shards.md), and the holds keep them there as they keep the cell's
(`server/knowledge/app/content_holds.py`). ClickHouse-only and Loom Lite have no content
shards and run none of this. A content namespace's holds are those of the namespace that
owns it, read from the Postgres record of the holds: its own, its shadow's target's, or for
a mirror its parent's `source` targets alone. Holds that do not parse, or more than 200
active, hold everything: every step below, the release leg included, leaves the namespace as
it is.

A content namespace's versions are sealed under its source keys ([content shard
keys](storage-authority.md#content-shard-keys)), which a namespace erasure deletes, so a
hold keeps a version by keeping a key that opens it:

- **`source` and `repository` targets.** The transaction that deletes a namespace's source
  keys first re-wraps under the hold's key each source key that seals a version a target
  names on the heads (`loom.content_hold_source_keys`, one row per hold and source key, none
  per document), source 0 of direct writes and repository documents included. The heads are
  read one writer bucket a statement on each shard. A read whose source key is gone opens it
  through an active hold's row, by the key number the head records, as the embedding drain
  does for a held version's queued chunks.
- **`document` targets** keep document keys: before any key goes, the step writes each
  `held_keys` row a named version lacks, its document key wrapped under a subkey of the
  hold's key, through the namespace's writer under the leases the step holds, so the batch
  log a restore replays holds it, and reads back the rows it wrote under sequential
  consistency. A read, the embedding drain and a writer's sealed metadata change open a
  version whose source key is gone through such a row.
- Each hold has one key (`loom.content_hold_keys`), made by Postgres under the org's wrap
  the first time a step needs it, and re-wrapped by a retirement of that wrap. A hold that
  keeps a key another hold already re-wrapped re-wraps it from that hold's row, so each hold
  reads through rows of its own.

**A namespace erasure under a hold** keeps the namespace's `ns_id`. It takes every writer
lease, marks the key step, so placements answer `ERASURE_RUNNING`, and turns the directory
row `dropping`, so reads leave the namespace out and writes answer `ERASURE_RUNNING`. It
writes the `held_keys` rows, then one transaction, under the claim a placement writes under,
reads the holds again, deletes nothing when they hold a target the first read did not,
re-wraps the kept source keys and deletes the namespace's source keys. An update that adds
targets to a hold of the namespace waits out the key step with `ERASURE_RUNNING`, as a
placement does. Then one `INSERT … SELECT` per writer bucket writes an `erased` head, with
no key, for every version whose sealing key is gone and that no active hold keeps. A hold
keeps a version only when it both names it and holds a key that opens it, so an unheld
version sealed by a kept key is erased too, and a hold placed after the step keeps nothing
it ended. The step marks the namespace for the [daily
recount](content-shards.md#the-daily-recount), since the heads carry no count correction,
and turns the row `active` again, its acknowledgement. The rule reads only current heads,
keys and holds, so a step cut short runs again to the same end. The next write at an address
whose keys went makes a key with the next number, so a held version still names the key that
sealed it.

**A user erasure** skips each version of a document an active hold names, with a
`hold_waits` row per hold, naming the erasure's saga, its scope (`user_id`) and the erased
user, which the document's writer writes into the batch log as well as the shard. A content
restore that writes what a user erasure may have missed over a batch of unknown outcome
skips a held document the same way, with the same rows on the shard
([restore](content-shards.md#restore)). The erasure reports `completed` while such a row
still waits. The hold fields of its status (`held_skipped`, `waiting_on_holds`) count the
documents a shard's waits keep beside the cell's `erasure_hold_waits`
(`hold_waits.shard_waits`), each under the lowest active hold its rows name and with no
turns, and a speaker erasure's derived documents apart, in its receipt's derived fields, as
on the cell. A document main holds a row of for the same erasure, which a cutover leaves on
both until its last step writes main's rows done, is counted once, by main's row: its
shard's wait counts only while it waits and main's row is done, and then adds nothing to
`held_skipped`. The hold's waiting erasures (`legal_holds.waiting_by_hold`) count, for each
erasure, the documents whose shard waits name that hold, of every scope, but one main still
waits on, with no reference: a shard's wait keeps none. Main's rows are read by the shard
keys of the documents the shards found, one row a document on each side. A removal request
also reads the shards: while a shard wait of an erasure's, but a derived document's, waits,
the erasure counts as waiting on its holds (`hold_waits.erasures_waiting`) and its removal
requests stay held, as for a wait on the cell. **The masking and compaction passes** read no
holds, and work on a held namespace, or one whose holds cannot be read, as on any other: a
version whose newest head is `erased` or `withdrawn` is never held, and a superseded or
deleted version keeps its segments.

**The release leg** (`content_holds.release_holds`, run by the source governance worker)
takes, each pass, up to `content_hold_release_page` holds with a key and no active record,
in key order from one picked at random and wrapping round to the first, so the holds a pass
leaves in place do not fill every page. For each it applies the rule above, under the writer
leases, to every content namespace the hold covered, then deletes the hold's key and the
source keys under it: what the hold alone kept is erased and unreadable, and the masking
pass removes its rows and `held_keys` rows. It then runs on each document whose `hold_waits`
rows no active hold names any more the step of each row's scope, and writes the rows' done
versions: the user step for a user erasure's; a speaker erasure's release, which purges the
decisions of the person's own documents and rewrites them, and ends the versions its rule
picks of the heads then of its derived and added documents, then resolves the erasure's
removal requests once nothing of it waits ([speaker
erasure](speaker-erasure.md#documents-on-content-shards)); and an `erased` head on each
version the row names for the others: a namespace's, a list's and a label reach's. The
[cutover copy](content-shards.md#the-cutover-copy) carries the cell's waits of every one of
these scopes with the versions the cell's release would end, or with none where that release
reads the heads then, and the label reach step writes its own on the shard with the versions
it would end ([erasure](content-shards.md#erasure)). Where a row names versions, one written
after them stays. A row of a scope the build has no step for stays waiting. It reads
`content_hold_release_page` waiting rows of a namespace at a time until they or its share of
the pass's time run out. A pass takes the shards, and a shard's namespaces, in an order it
draws at random, and walks the waiting rows of a namespace with more than a page of them
from one picked at random, wrapping round once. Each shard has an even share of the time the
pass has left when its turn comes, and each namespace an even share of its shard's, so a
walk that ends early passes its time on. The rows a hold still names, which every pass reads
again, then do not keep the walk from the rows after them, nor from the namespaces after
theirs while their shard's share lasts: a namespace whose rows outlast its share is read to
the end of the page that passes it, one page at least, and every other one is walked whose
turn comes before the shard's share runs out. A shard with more namespaces than its share
has page reads for leaves the last of them, in the order drawn, to a later pass, which draws
another. A hold whose release fails, a shard that cannot be read, and a namespace whose
holds cannot be read or whose step fails each wait for a later pass, while the others run.
Each of these is noted on the pass as a failure, except holds that cannot be read. A
namespace being restored or dropped, or [moved](content-shards.md#moving-a-namespace) and
not flipped yet, leaves each hold that covers it for a later pass, counted `not_active` in
the pass outcome. The hold's active namespaces get the rule at once and not again at each
pass that leaves the hold: the worker's process keeps a record of each hold it left in
place, with the namespaces it ruled, each by its id, generation and shard entries, for an
hour after its last write and for 10,000 holds by default. A namespace is so ruled once more
when one of the three changes, as after a restore, a move's flip, its org's [move between
cells](cells.md#content-shards), a change of its writer-bucket count or a namespace erasure
while no target of an active hold applies to it (a mirror takes its parent's `source`
targets alone), which gives it a fresh id, and each active one where the record is gone:
after a restart, in another process that takes the workers lease, after that hour, or once
the bound dropped it. A hold is named, by org, namespace and number, in an info log line by
the first pass that leaves it while its record lives, and at debug by the later ones. A pass
cut short runs again to the same end. The [compaction
pass](content-shards.md#the-compaction-pass) deletes a wait's rows, the user's id with them,
90 days after its done row, and with `erasure_reclaim_enabled` off the masking pass does,
with its daily step. A done row goes to the shard alone: a restore that loses it leaves the
wait to a later pass, whose step finds nothing left to end.

The leg marks the pass behind, so the next one runs
`knowledge_source_governance_behind_interval_seconds` later, only for work a pass can do at
once: a full page of holds, which more may follow, holds or shards the pass's time ran out
before, namespaces their shard's share ran out before, and a namespace's walk its share cut
when the rows it read last held one no hold names, as those after them may. A hold on a
namespace that is not active, a walk cut over rows a hold still names, and a failure that
stops either step, do not: each can last, and the worker would otherwise run every leg at
the shorter interval for as long as it does. A full page counts whatever became of its
holds, so a page or more of holds that stay in place keeps the pass at that interval. While
the cell gate is shut, the leg lets go of no hold and runs no wait, and the walk it ends
does not mark the pass behind ([moving an org](cells.md#content-shards)).

**A content restore** replays the batch logs, which carry the `held_keys` and waiting rows
but no `erased` head of the rule, so it applies the rule again to each namespace it brings
back whose holds' owner has a hold record, active or released ([content shard
restore](content-shards.md#restore)): a version a step or a release ended after the backup
stays ended, and a held one stays readable.

## Erasure and a hold

The namespace erasure's step `legal_holds.release_erased` runs after
`living_documents.delete`:

- A hold released before the erasure is written once more with its reason, targets and
  subjects scrubbed, and its older versions are deleted. Its number stays, so it is never
  reused.
- An active hold outlives the erasure by design: it is marked `erased_at` and kept. When it
  is released, the release writes it scrubbed, and the release leg deletes its older
  versions, with the matter and the subjects, on its next pass.

Org deletion (`org.delete`) is outside hold scope: it removes held documents and every
hold with the org's other rows. Preserve what a matter needs (`erasure.export`, the
store's own copies) before an org is deleted.

## Source entry points

- `server/knowledge/domain/legal_holds.py`: the hold, its targets, `HeldSet`, the coverage
  SQL (`HELD_DOCUMENTS_SQL`) and `would_run_sha256`.
- `server/knowledge/store/legal_holds.py`: every statement on `loom.legal_holds` and the
  coverage reads; `server/knowledge/store/pg_legal_holds.py`: the holds' record under the
  Postgres authority.
- `server/knowledge/app/legal_holds_boot.py`: the first boot's copy into the record, the
  two directions of `loom reconcile` (`write_back`, `record_behind`), and the levelling
  each pass of the release leg starts with (`record_behind`).
- `server/knowledge/app/legal_holds.py`: `held_set`, `held_documents`, `assert_not_held`,
  `assert_tags_kept`, `table_ttl_reason`, the five handlers and the admin-only fields.
- `server/knowledge/store/documents.py`: `_refuse_held`, the funnel's backstop.
- `server/knowledge/app/hold_release.py`: the release leg, its evaluators and its cursor;
  `server/knowledge/workers/source_governance.py`: the worker that runs it.
- `server/knowledge/app/document_removals.py`: the deferred records and the catches in
  `privacy_remove` and `tombstone_again`.
- `server/code/app/index/repo_documents.py`: `_retire` and `_Keeps`, the repository
  document leg's deferral.
- `server/identity/app/namespace.py`: `_refuse_table_ttl_under_holds`.
- `server/erasure/app/saga_steps.py`: `_step_release_erased`, `DOCUMENT_STEPS`,
  `beside_holds`, `held_by_address`, `record_held_waits`, `rebuild_document_index`;
  `server/erasure/app/replay.py`: `_beside_holds`, a replay's document steps;
  `server/erasure/store/steps_ledgers.py`: `scrub_released_holds_by_namespace`.
- `server/erasure/domain/held_scope.py`: `DocFilter` and `HeldScope`;
  `server/erasure/store/steps_held.py`: the held reads of a scope and a release's keys;
  `server/erasure/store/mutations.py`: `DOC_FILTER_KINDS`, `DOC_FILTER_EXEMPT`,
  `doc_filter_sql`.
- `server/erasure/app/hold_waits.py`: `record_waits`, the request gate, the hold fields,
  `RELEASE_RUNNERS` and `run_released`; `server/erasure/store/hold_waits.py`: every
  statement on `loom.erasure_hold_waits`.
- `server/knowledge/app/content_holds.py`: the holds of a content namespace, the `held_keys`
  rows, the re-wrap, the hold rule and the release; `server/knowledge/store/hold_keys.py`:
  the hold keys in Postgres; `server/knowledge/store/shard_holds.py` and
  `server/knowledge/domain/content_holds.py`: the shard statements.

## Invariants

- No document a hold covers is tombstoned: every tombstone goes through the funnel, which
  reads the holds.
- An unreadable hold list holds every document of its namespace.
- A mirror holds no hold of its own: its namespace's source targets keep its copies, and
  no document or repository target of the namespace applies there.
- A background deletion a hold stops is recorded on the hold, and after the release runs
  only if its cause's evaluator says so; with no evaluator it waits.
- A hold is placed only while no table TTL reaches documents or chunks, and a namespace's
  retention is not turned on or changed while one of its holds is active. The deployment's
  `LOOM_RETENTION_DOCUMENTS_DAYS` and `LOOM_RETENTION_CHUNKS_DAYS` are the operator's to
  leave unset.
- Only a namespace admin learns a hold's id or matter.
- A reconcile writes only rows a hold write wrote, at their own versions, and never moves
  a hold back to an older version: it places no hold and releases none.
- An erasure skips every document a hold covers and finishes for it once no hold does, but
  for the mention links a person's erasure deletes with their entity records; a namespace with
  an active hold is never removed. No document moves from an address an
  erasure waits on, or to one, until the release leg has run for it.

## Related

- [Retention and erasure](../features/memory/retention-and-erasure.md#legal-holds)
- [Knowledge documents](../features/knowledge.md#replacing-editing-and-deleting)
- [Storage layout](storage-layout.md)
- [Storage authority](storage-authority.md)
