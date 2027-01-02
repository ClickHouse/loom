# Document sources

A document source pulls files from a document store (a shared-folder store, a page
store, a project tracker, a meeting store) into a namespace's documents and keeps them
in step, on any shared namespace or collection. This page is the design of sources of
many items given as pasted links, per-user connected accounts, an org-wide crawl, and
access that follows the store's own permissions. The caller's view of today's sources is
in [knowledge: document sources](../features/knowledge.md#document-sources); parsing is
in [document extraction](document-extraction.md). Optional provider notifications
request the same sync path; [source push](source-push.md) describes their setup,
authentication and lifecycle. A remote MCP server is read by the
[source worker](mcp-source-worker.md), which holds its credential; the
[worker boundary](mcp-source-worker-boundary.md) states what crosses to Loom. What a
source's reader can prove, the read mode that follows and how stale each of its clocks
may get is its [source contract](source-contract.md).

## What changes

| Today                                                                                                  | With this design                                                                                                                                                                                                                                  |
| ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A source holds 1 to 20 folders, projects, pages or databases, and no op changes its `config`.          | A source holds up to 300 items of mixed types, given as links or ids, and `knowledge.source.update` adds and removes them ([items](#items-and-links)).                                                                                            |
| One shared credential per source, typed by an admin.                                                   | A shared credential, a person's own connected account, or a delegated service account that reads many people's drives ([credentials](#credentials)).                                                                                              |
| Every reader of the namespace reads every synced document.                                             | A source's `access` is `namespace`, `mirrored` or `observed`; a mirrored document is shown only to a reader the store says may read it, and an observed one only to a presenter whose own listing held it ([access](#access-follows-the-source)). |
| A `linear` source reads project documents only.                                                        | A `linear` source reads its teams' issues with comments, projects, project updates and, on a restricted namespace, customer requests ([tracker teams](#tracker-teams-and-workspaces)).                                                            |
| A `recording` source reads meeting-store transcripts (`meet`) or cloud-recording transcripts (`zoom`). | Meeting notes and transcripts that the meeting store saves to the shared-folder store come in through a `gdrive` source; `recording` keeps `zoom` only ([meetings](#meetings-through-the-shared-folder-store)).                                   |

## Any namespace

A source can be registered on any active shared namespace or collection; who may
register which kind is in [credentials](#credentials). `add` on an inactive namespace
answers `NAMESPACE_INACTIVE`, and `add` and `update` answer `ERASURE_RUNNING` (409,
retryable) while an erasure that will still run names the namespace, so no source writes
into a mirror the erasure is clearing. A source on a repository's trunk code namespace
still tags each document `repo:<id>`, so the repository's `code.context_pack` and
`loom_search` legs read them as today; on any other namespace, a branch namespace
included, it does not. A person's own place (a `col-me-…` collection, a `personal-…` or
`u-…` namespace, a namespace claimed at sign-up) holds no source (`PERSONAL_NAMESPACE`):
a `user_id` erasure erases what the person wrote, and a source's documents are the sync
worker's. The sync skips a source whose namespace is inactive; the cleanup of a stopped
source runs whatever its namespace's state.

Under the Postgres authority, a source in a content namespace waits while its org's
embedding or extraction backlog passes its bound, each of its turns holds one of its org's
turn slots, and a Drive folder source reads Drive's change list in place of its listing
([backpressure](content-shards.md#backpressure),
[change feeds](content-shards.md#change-feeds)).

A source ends with its namespace: `code.repo.remove`, `namespace.delete`,
`collection.delete` and a namespace erasure each retire the namespace's sources under
its source lease, clearing their credentials, as `code.repo.remove` does today, so no
source outlives its namespace with a sealed credential or writes back what an erasure
took. `code.repo.remove` also writes the repository's own `loom.code_repos` row inactive
with its fetch token cleared, so a removed repository keeps no sealed token either.
A worker source registration goes inactive with its config and items unchanged,
its credentials cleared, as are a crawl row's selected addresses, approval and
registrant, and its copies queued for retirement like a mirrored source's: they carry
the sync worker's actor and the source's `source-id` tag, which mirror retirement finds
them by ([stored copies](mcp-source-worker-boundary.md#stored-copies-and-refresh)). A
namespace erasure purges every mirror the namespace has had, worker copies included. A
source assigned to a worker subject is queued too, under the namespace its copies live
in ([removing an assigned source](#removing-an-assigned-source)).

`knowledge.source.remove` removes a worker source as namespace retirement does: its
owner, with the writer role, or the namespace's administrator writes it inactive, its
credentials cleared, its stored registration kept and its copies queued for retirement,
and answers `documents_pending` 0, as for any mirrored source. An assigned source has
its own rule for who removes it and what the answer counts.
`knowledge.source.check`, `rotate`, `push_configure`, `push_status` and
`push_confirm` refuse a worker source with `SOURCE_WORKER_OWNED`, and so does `update`
for a change the source does not take, where the field's own refusal does not answer
first; `paused`, which pauses or resumes it, is one of
[the changes it takes](../features/knowledge.md#what-update-changes-on-a-worker-source).
`sync_now` records a refresh
request for a registration that keeps copies
([pause, resume and refresh on request](mcp-source-worker-boundary.md#pause-resume-and-refresh-on-request))
and for an assigned source. The refusal
does not clear on retry, and `add` refuses the name of a removed one the same way,
except a removed assignment's, which is free once its retirement entry is cleared.
`knowledge.source.list` and `inspect` answer a worker source's `kind` as `mcp` whichever
marker it carries, and withhold its `owner_subject`, `created_by`, `items`, `config`,
`sync` and documents, with `owned_by_caller` false even for its owner. A source assigned
to a worker subject shows its items, its `sync` and who syncs and manages it, and
accepts `sync_now` ([assigned sources](#a-source-a-worker-syncs-for-an-agent)).

A source's sync state is keyed by its namespace and name, and a mirrored source's by its
mirror and source id, so the namespace's erasure covers it and a later source of the same
name resumes none of an earlier one's listing. It lives where
[storage layout](storage-layout.md#cursors) places it: a `knowledge_source:<name>` row
of `loom.code_index_state` under ClickHouse-only, and in Postgres mode a row of
`loom.cursors`, with its maps keyed by document in `loom.cursor_entries`, beside the
document heads it feeds. There the row also names the registry source id it was written
for, and a read passes the id of the source it reads, so a state an earlier source of the
name left, which a restore of either store can bring back, reads as none and the source
lists in full.

A sync pass reads every source's state once, to order the turns, and no turn runs on
that read. A turn takes the source's turn lease and then, under the namespace's sources
lease, reads the registration and the namespace's state row again; it lists, waits and
records from that read, so a file's wait, a child page or a request written since the
pass began is kept. A source removed or replaced since the pass listed it gets no turn.
A sources lease busy past its wait ends the turn before it starts: nothing is written,
the pass counts the source neither way, and a later pass tries again. A mirrored source's
own state row is read where its turn reads it, under the mirror.

**Where turns run, and how many at once.** The `knowledge_source_sync` worker runs on
every workers pod under the Postgres authority, of every shard group, whether or not the
pod leads, and on the leader alone under ClickHouse-only (`leader.runs_shards`). Each
process runs up to `LOOM_KNOWLEDGE_SOURCE_SYNC_CONCURRENCY` turns at once (4 by default,
1 to 64): the sources with a sync request first, oldest request first, then the rest,
from where its last pass stopped. A workers pod orders the rest by the rendezvous hash
of its host name and the source id (`shards.rank`); a process that syncs alone keeps the
registry's order, so a new leader resumes where the last one stopped. Each pod ranks the
sources its own way, so pods rarely reach for the same source, and a turn takes its
source's turn lease without waiting: a source another process holds is skipped, so no
source runs two turns at once. On a workers pod a source whose last turn ended within
half the sync interval is left to the process that ran it, unless a sync was asked for,
that turn ended `dependency_hold`, or the request worker ran it (a prompt turn, a
reduced turn that the pass's turn follows): the pass leaves it out of its order, by the
states it read at its start, and a turn checks again on the state it reads
under the sources lease, reading the maps by document only once the source is due. Both
reads also leave, on every process, a source whose upstream hold is still in force, so a
hold another turn set since the pass began is not cut short. So with several pods each
source turns between half an interval and an interval apart, and a pod takes no lease
for a source another pod just turned. One process alone, and `loom knowledge sync`, turn
a source however recently it turned. The retirements of removed sources and the mirrored
sources run only where the pass is deployment-wide: on the pod that holds a fresh
deployment lease, asked again before each source, and in every process where the sync is
not sharded. A pod that leaves such work to the holder does not idle while there is any,
so a pod the lease moves to, whose sync loop runs on, takes it within one sync interval.
A process judges its sync leg without the sources it left to another process
([source failures](../features/knowledge.md#source-failures-and-the-workers-health)).
Turns of one namespace that start together, up to the concurrency on each process that
syncs, queue on its sources lease at their start and at their state write, and wait up to
30 seconds for it. A state write still waiting then fails its turn.

Each turn has its own document budget, `LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN`
(500 by default): the files it fetches and writes and the documents it retires, an
unchanged listed file not counted. A turn that reaches it ends with `cut_reason`
`documents` and leaves the others running. The pass's retirement of removed sources has
one more budget of that size. A turn handles its listed items newest
first, by their revision time: a turn cut at its budget has written the newest, and the
next turn, which lists again, starts at the newest it did not write, so an item edited
during a backfill moves to the front and is stored at its new revision. The first full
listing of a source records when it started (`changes_from`) and the first one that
completed records when it ended (`first_full_at`), each once, in the sync state. A source
that lists in full over many turns, a Slack source walking its channels or a `recording`
source read by scope walking its users, dates the start from the first turn that began a
walk and the end from the first turn whose walks recorded a full listing
(`full_listed_at`). A GitHub source dates the start from its first turn and the end from
the first complete turn that ends a repository's full listing once every repository has
had one.

**A pass a dependency outage holds.** While the process holds the embedder or a store
([a dependency that is down](failure-and-recovery.md#document-ingest-and-source-sync-while-a-dependency-is-down)),
a sync pass starts no turn, mirrored or not, and one that the hold met midway starts no
further turn; the request worker starts no prompt turn either. The
pass marks itself behind, so the next one runs after
`LOOM_KNOWLEDGE_SOURCE_SYNC_HELD_INTERVAL_SECONDS` (60 s; 10 to 300), not the sync
interval or the idle interval: the first turn after the dependency recovers starts at
most the hold's longest backoff (300 s) plus that wait after it. An extractor service
the process holds stops no turn: a file whose format is routed to it waits with no
fetch, its turn ends `dependency_hold` with every other file handled, and the pass keeps
the sync interval: a hold lasts at most 300 s, under the interval's default of 900 s, so
the next pass fetches the file. A source whose upstream did not answer holds itself
(`sync.dependency_hold`) and is skipped until its hold ends or a sync request other than
the one the held turn read is recorded, while the pass goes on with the other sources.
The hold keeps that request (`request_read`, empty for none): a held turn keeps the
request it read, so that request never ends the hold it led to, and one recorded during
the turn, before the hold was set, does. A call that finds a full request waiting that
already covers it records none (`sources.request_over`), so it does not end the hold;
`sync_now` with `full`, and a configuration change that asks for a sync
(`sources.request_for_change`), always record one. A mirrored source is skipped the same
way: its turn writes the hold to its namespace row as well as under the mirror. A held
turn ends `dependency_hold`, which reads as passed, not failing, and records no item's
try.

**A source whose upstream turned its API off.** A turn that meets the upstream's answer
that its admin turned the API off ends at once `upstream_disabled`, a failing status, and
charges no item. The pass skips the source until an admin updates it or asks for a sync
after that answer, or a passing check or scheduled probe of the API the turns call clears
the status with a request recorded
([an upstream that turned its API off](failure-and-recovery.md#source-freshness-and-an-upstream-that-turned-its-api-off)).

**A source that failed is probed on a schedule.** The `knowledge_source_probes` worker
probes each source in `failed` or `upstream_disabled` whose credential Loom holds, once
per `LOOM_SOURCE_PROBE_INTERVAL_SECONDS`, the schedule the live operations' probes keep,
under the source's turn lease and upstream budget. It records what it found as the
source's `sync.probe` (status, time, failures in a row and a fixed reason), which
`knowledge.source.list` and `inspect` show, and a passing probe of a turned-off API
releases the source as a passing check does
([scheduled probes](failure-and-recovery.md#scheduled-probes)). A connected, crawl,
mirrored or worker source is not probed: its credential is its owner's or its worker's.

A sync request's `requested_at` is stamped to the microsecond, with the fraction always
written. A turn that completes clears the request it read at its start, compared by
equality, so a request recorded during the turn has another stamp and waits for the
next turn. A call that records none leaves the request the turn read, and the turn
clears it: a `sync_now` without `full` or `loom knowledge sync --full` over a waiting
full request, and a provider notification over any waiting request. A notification
that arrives while a turn runs on the request is the exception: the turn leaves a new
request in place of the one it clears
([from a delivery to a turn](source-push.md#from-a-delivery-to-a-turn)).

**A request's turn starts without the poll pass.** The request is `requested_at`; what
starts its turn early is a marker, a `knowledge_source_request:<name>` row of
`code_index_state` in the source's namespace whose value is `pending` or empty
(`server/knowledge/store/source_requests.py`). `sync_now`, an `update` that asks for a
full sync and a verified change notification write it under the sources lease
(`sources.start_soon`), only for a source
shown to every reader of its namespace whose last turn ended `ok`, in an active
namespace with no erasure open; `sync_now` answers the earliest start as `starts_after`.
The `knowledge_source_requests` worker scans the pending markers of every org every 60
seconds, in key order from its resume cursor, a keys-only statement that returns at
most 1,000 markers. A marker costs no read while its earliest next try, kept in the
process, is ahead, while the shared document allowance is spent, and while another
process holds the source's turn lease. Otherwise the worker takes the turn lease and
settles the marker under the sources lease (`source_sync._prompt_start`):

| What the read finds                                                     | Marker  | Turn                             |
| ----------------------------------------------------------------------- | ------- | -------------------------------- |
| An erasure open on the namespace                                        | kept    | none; tried again after the gap  |
| The last turn finished less than the gap ago, or a hold is in force     | kept    | none; tried again when it passed |
| No source, one not shown to every reader, or an inactive namespace      | cleared | none                             |
| No request, or a last turn that did not end `ok`                        | cleared | none                             |
| A request on a served source whose last turn ended `ok`, the gap passed | cleared | the poll pass's turn             |

The gap is `LOOM_KNOWLEDGE_SOURCE_SYNC_REQUEST_GAP_SECONDS` after `last_synced_at`. The
hold is one sync interval after a turn that served a request and found nothing to
write; `sync_now`, `update` and `loom knowledge sync --full` end it
([the hold](source-push.md#from-a-delivery-to-a-turn)). The turn is the poll pass's (`_sync_one`), recorded under the request worker's name, so a
source's state, counts and documents are what a poll turn writes. It is a reduced turn:
the archive import legs of the request worker's pass share 30 s, a GitHub prompt turn
lists only the boards whose last listing started a sync interval before, and all such
turns of a process handle `LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN` documents per
sync interval between them, one turn's budget. So the source's next poll turn does not
wait half a sync interval on a workers pod: the prompt turn records `prompt_synced_at`
beside `last_synced_at`, and a pod does not count it as a recent turn. A poll turn clears a
pending marker at its start, so a request the poll pass served starts no second turn. A
source whose last turn failed gets no marker and no early turn: its provider sees no more
requests than polling sends. The marker is latency only: with the worker stopped, a
marker lost, or a pass cut inside a turn after the marker was cleared, the request stays
in the sync state and the poll pass serves it. An erasure of the namespace purges the
markers with the table's other rows.

On the dashboard, the Documents page's Sources button opens the sources of the namespace or
collection in view; the repository card keeps its own.

### Pass records and listing progress

Every pass over a source leaves one row in `loom.knowledge_source_passes` per namespace
that holds its copies (`server/knowledge/domain/source_passes.py`): a native turn once it
wrote its state, a worker subject's turn at its last commit, and a worker turn that ran
past its bound without one, which the source's next claim folds in under the sources
lease and records as `failed`. A fold that fails is logged and counted
(`loom.source.pass_records`, `result` `unfolded`) and never fails the claim. The count is
of failed folds, not of lost turns. A fold whose write was not answered may have landed,
keeping its counts in the listing with no pass recorded; otherwise the state still names
the lapsed turn. A later claim then folds it again if the new turn's worker dies before
its first commit, and a claim retried after a failure past its fold, such as its budget
lease, can count the same turn again. Once the new turn commits, the lapsed turn's counts
are lost: it records no pass, and the listing's progress drops its pages and documents.
A source whose copies live in its namespace's mirror, native or assigned, records its
counts in a row under the mirror and only its codes and times in a row under its own
namespace, so no count read off a mirror's copies leaves it. The rows are inserted after
the turn's leases are released, and only once every live replica runs the migration that
adds the table, since an older build's namespace erasure has no step for it; an insert
that fails is logged and counted (`loom.source.pass_records`) and never fails the turn.
The namespace erasure deletes the rows under the namespace and those under its mirrors
(`knowledge_source_passes.delete`).

The source's current listing lives in its sync state beside the full-listing time
(`listing`): in the namespace row, or in the mirror row for a mirrored native source and
a worker source whose owner's copy the sync keeps. Each turn that ends adds its pages and
documents, so they only rise within a listing, unless the claim after a lapsed turn fails
to fold that turn's counts in (above). Only a turn that lists the source from its
start begins a listing where none runs (`source_passes.begins_listing`): a native turn
that is full or begins a walk over many turns (`TurnResult.walk_began`), as a Slack
channel's, a Notion workspace's generation, a GitHub source's first listing, a Linear
team or workspace source's first issue streams and a registration's read of every
resource it selects, and a worker turn whose claim handed out no checkpoint, or that is
full. A full turn of a Linear team or workspace source lists ids alone, and one of a
worker source whose owner's copy the sync keeps reads only the resources that are due,
so neither begins one, and a GitHub turn is never full: each repository is listed whole
at its own times, so a full sync begins none either. A turn that starts a team's own
issue stream once the source gained the team, or reads a repository the source gained
from its first issue (`TurnResult.item_began`), goes on with the listing that ended,
which then runs until that team or repository is read whole. Any other turn lists only
what changed since, from the source's stamp or the worker's checkpoint: it leaves its
pass record and counts toward the write rate, and the listing keeps its own count, so a
source past its backfill shows what its last complete listing read rather than what its
last turn changed, and a source synced before the build that keeps listings shows none
until a turn lists it from its start, which a GitHub source or a Linear team or
workspace source does only at its first turn. A native turn that listed nothing and did
not end `ok` leaves the listing as it was. A native turn adds only the documents it read
where the last turn stopped (`source_passes.documents_carried`): every one of a source
whose turns go on from there, a worker source whose owner's copy the sync keeps, a
Linear team or workspace source, whose streams read on from the page each was reading, a
GitHub source, each repository's listing from its stamp, and a recording source read by
scope, whose walk goes on from the last user it wrote; a stream cut inside a page, or
whose run failed and starts over, reads those issues again, and they count again, and so
do the changes a Linear source's shared stream or a GitHub repository's listing reads in
a team or repository the listing already read, and a repository whose next full listing
comes due within it, so the documents can pass the source's size by what changed during
the backfill. A Notion workspace adds the pages its traversal handled the first time in
their generation (`TurnResult.documents_walked`). A Slack listing holds instead what its
channels' walks counted, each channel's newest walk once (`walk_documents` in the
channel's entry, counted afresh when its walk starts again,
`source_passes.walked_documents`), and never less than it held: a full request, or a
walk due again while another channel's walk keeps the listing open, reads a channel's
history again without counting it twice. What each turn lists again, a Slack source's
recent days and any other kind's documents from its own stamp, counts as the most one
turn saw (`ListingProgress.relisted`, `source_passes.advance_native`). A native listing
ends with a turn that reached its end and read every item of its kind whole
(`source_passes.listing_ended`), and only such a turn's pass is recorded `complete` and
`ok`: a Slack turn ends complete with channel walks still open, which later turns go on
with, and its items are the channels its walks read (`slack.walks_read`), whose
finished walks date its full listing (`full_listed_at`). A Linear team or workspace
source's items are the teams it reads issues of, each read whole once its own issue
stream ended and it joined the shared stream (`linear.TEAM_SETTLED`), and a Notion
workspace's item is its workspace, read whole once its traversal's generation is done,
so a turn the generation goes on after ends no listing. A worker turn whose
claim handed out no checkpoint, after a new row version or a listing that keeps none,
lists from the start, and so does a full one while no listing runs: its first commit
begins the listing its counts go to, in place of the one the last turn left. A worker
turn's own commits carry its running counts, which `progress` adds to a listing that
runs until its last commit folds them in. The sync state names the turn its counts are
(`counts_turn`): a turn bound to a revision of the spec writes none and keeps the last
turn's, so neither its progress nor its lapse counts them again, and it records no
pass; a claim that folds in a lapsed turn's counts drops the name, so it folds them
once.

Who sees what (`source_passes.counts_shown`): every reader of the namespace sees the
listing, the write rate and the counts of the last good passes of a source with a shared
connection or assigned to a worker subject whose copies every reader of the namespace
reads. Any other source's counts describe copies only some readers may read: every caller
gets `scope: admitted` with only the documents they may read, which the catalogue counts
from its card. A document of a source with a shared connection can carry a removal entry,
and a copy of an assigned source whose copies live in the namespace carries its upload's
label; a pass counts each for every reader, so a caller whose labels may hide a document
of the namespace, or could not be read, gets `scope: admitted` with no figure, as the card
counts every document too (`source_passes.counts_shown_to`, [counts over every
document](labels.md#counts-over-every-document)). A source's last good passes go only to a
caller shown its `sync` block, read from the passes of the last seven days
([coverage](../features/knowledge.md#coverage-passes-and-backfill-progress)).

### What Loom has not read

A native turn binds one collector for its listing (`source_unread.collecting`,
`server/knowledge/app/source_unread.py`), and the turn's readers note into it each item the
listing saw and did not read, with a reason (`server/knowledge/domain/source_unread.py`):

| Reason                     | Noted by                                                                                                                                                                                                                                                                   |
| -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `excluded`                 | the sync gate, for an item a rule (`rule_id` the rule's id) or the retention (`retention`) keeps out; a Slack turn, for a channel the follow item's patterns refuse (`follow_exclude`); `write_document`, for a document a person erasure's keep-out entry keeps out whole |
| `not_member`               | a Slack turn, for a channel the app is not in                                                                                                                                                                                                                              |
| `shared_channel`           | a Slack turn, for a channel shared with another organisation                                                                                                                                                                                                               |
| `pending_notice`           | a Slack turn, for a followed channel waiting for its notice                                                                                                                                                                                                                |
| `over_cap`                 | a Slack turn, for a channel past the follow limit; a worker's commit, from its count                                                                                                                                                                                       |
| `acl_stale`                | a worker's commit, from its count of documents whose access list is older than the source's permission lag, which an assignment that states none takes from `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`                                                                      |
| `ignored_label`            | a `github` turn, for a listed issue or pull request one of whose labels the repository item's `ignore_labels` names (`label:<name>`, the label as the list holds it)                                                                                                       |
| `creator_excluded`         | a `notion` workspace turn, for a page whose creator an `exclude_creator` item names (`creator:<index>`, the item's index in the source's items, never the creator's id)                                                                                                    |
| `too_large`, `over_budget` | a worker's commit, from its counts                                                                                                                                                                                                                                         |

Outside the collector a note does nothing, and a repeated (reason, address) counts once
while the part remembers fewer than 2,000 of them. Only the turn that ends a complete full
listing records it, at its end and before its state is written (`flush`): a full turn that
completed, a Slack or `notion` workspace turn that dates a new `full_listed_at`, or a
complete `github` turn that ends a repository's listing once every repository has had one
(`listed_whole`). A delta turn's notes are partial and are dropped, so the record always
describes the last complete full listing. Those three listings span many turns. The turn
that ends a Slack listing notes every channel's reason, but each kind's record holds, of
the items kept out one by one (by the sync gate, a keep-out entry, an ignored label or an
excluded creator), only those that turn saw, so those counts are a lower bound. When that
Slack turn's channel listing for the follow item failed or stopped at its page limit, the
channels its patterns refuse are not all known, and the record names `excluded` in
`uncounted` (`note_uncounted`). A worker source's commit that ends a complete full listing
records the counts it carried, with no address (`counted`).

A record is a summary in the source's sync state and a sample of its addresses in a table.
The summary lives under `unread`, in the namespace row or, for a source whose sync state
lives in the mirror, in the mirror row: the listing's id (its pass id), when it was
recorded, and two parts, `shared` and `private`, each with exact counts by reason, the
reasons whose count could not be read (`uncounted`), whether the sample left an address out
(`truncated`) and the keep-out lines. The sample, at most 500 addresses a part, drawn round
robin across the reasons so none crowds out another, goes into
`loom.knowledge_source_unread`, the shared part's rows under the source's namespace and the
private part's under its mirror; the rows expire after 30 days. A part is `truncated` when
an address it noted is not stored: past the sample's bound, in the private part of a source
with no mirror, or while the rows are not inserted yet (below). The part keeps how many rows
it stored, and an inspect that reads fewer, once they expired, answers `truncated` too. Each
keep-out entry that held a document gets one line in its part, at most 200 a part: the
entry's id, its date and how many documents it held, never an address, a title or the
person. The entries are those of the source's namespace, whose entries every write of the
source applies, also where its copies live in the mirror, and the lines are dated from that
namespace's entries. A held document the turn did not fetch, past the source's or the org's
document bound, is not in the count.

An entry is private when every item of its source is a private entry (a source whose copies
are not shown to every reader of its namespace, live in the mirror, or that reads private
chat channels: `all_private`); only such a source lists private items.
`knowledge.source.list` and `knowledge.source.inspect` answer `unread` to a namespace admin
alone (`answers`): the shared part, byte-identical whether or not the listing noted private
entries, so nothing an admin receives is computed from one. For a source whose every item is
private the admin gets `private_only: true` with no counts, from the source's configuration
and with no read, so it is never told that the listing read everything. Of a source
assigned with namespace access, an admin whose labels may hide a document of the namespace,
or could not be read, gets the listing alone with every reason in `uncounted`
([labels](labels.md#reading-labelled-rows)). List and inspect
both carry the keep-out lines in `items`, and inspect adds the sampled rows of the source's
namespace, which holds the shared part's rows alone. A failed read answers `unread: null`
and names `unread_failed` in `degraded`.

A native listing counts no copy under `acl_stale`: the access lists its sync reads carry no
read time of their own, their evidence being the source's listing time, and a recorded
listing has just completed. A worker reads each list apart from its listing and counts the
documents whose list is past the source's lag itself. A failed date read of the keep-out
entries keeps their lines with no date. The rows are inserted only once every live replica
runs migration 434, since an older build's namespace erasure has no step for the table; a
failed insert keeps the summary the source had and never fails the turn. The namespace
erasure deletes the rows of the namespace and of its mirrors (`knowledge_sources.retire`).
The metric `loom.source.unread_items` counts the items each record did not read, by
`reason`, once the sync state that holds the record is written (`recorded`).

### Check a link

`knowledge.source.locate` (`server/knowledge/app/source_locate.py`) tells a namespace
admin where Loom stands on up to 20 links or stored addresses, read from stored state
alone: it calls no upstream. Each entry answers each distinct document it names, at most
16, with `more` set past that or when a read by stored link reached its bound of 17 rows,
in this order:

1. The documents its link forms name (`resolve`, `server/knowledge/domain/source_locate.py`):
   a page or file store's link forms (`source_links.document_addresses`), a code host's
   issue or pull request (`github.link_addresses`: the address its segment names, then
   the other, since the two share one sequence of numbers), and for a chat message link
   its thread, its day and its channel's prefix in each workspace a chat source of the
   namespace reads. A source that keeps a copy per source gets the forms with its suffix
   (`mirror_uri`); the plain forms stay for any other source of the kind, or for none.
   A link pasted with no scheme on a host a native kind's links live on reads as an https
   link (`source_links.web_link`). Any other entry that is not an http(s) link is a stored
   address, owned by the one source whose address form it is.
2. The copy each source assigned to a worker subject keeps of the id its approved link
   pattern takes from the link (`source_contract.link_id`), at the address it stores
   that copy at (`assigned_source.copy_uri`). Only a pattern whose fixture check passed
   under the digest of the spec the source runs counts (`conformance.link_pattern_for`):
   a revision's pattern counts once a namespace admin approved the revision.
3. The documents whose stored `source_link` is the link: the namespace's, then the
   mirror's copies, each in address order. Such a match stands while its newest row,
   deleted or not, still stores the link.

Of the namespace, locate reads its own rows, never its derived shadow, and serves the
caller only what a read of those rows serves it. The stored-link read takes the request's
label condition over them, and a document whose newest row the condition hides answers as
an address that holds nothing (`documents.label_hidden`), as `knowledge.get` answers it
([reading labelled rows](labels.md#reading-labelled-rows)). A live document the withhold
bound leaves out is not found by its stored link: it answers `withheld` only at an address
its entry gives, by a link form, a link pattern or the address itself. A retired document
answers `retired` whatever the bound.

The stored-link read has no `FINAL`, so a retired document's link is found, and its label
condition judges each stored version rather than the head. `loom.documents` is partitioned
by month and no merge crosses a partition, so an earlier version of a document whose
newest row carries a removal entry it lacks stays readable. Such a version, and a document
the withhold bound leaves out, can take a place in the bound of 17 rows and set `more`,
though the answer names neither.

Each address answers the first state that holds:

| State         | When                                                                                                                                                                                                                      | `reason`                                                                                 |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| `excluded`    | an active person-erasure entry keeps the document out whole, and no live head holds it                                                                                                                                    | `person`                                                                                 |
| `excluded`    | its source's exclusion list names the address                                                                                                                                                                             | `excluded`, with `rule_id` `exclude_list`                                                |
| `retired`     | its head is deleted                                                                                                                                                                                                       | the removal's cause; empty for none                                                      |
| `withheld`    | a live copy in the namespace of a source assigned to a worker subject whose worker has not verified it within the bound ([copies of a connection nobody verified](#copies-of-a-connection-nobody-verified))               | `unverified_copy`; `stale_copy` past `LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_MAX_AGE_SECONDS` |
| `withheld`    | a live document in the namespace of a native source whose admin chose withhold, while its deletion clock is past its bound or unknown                                                                                     | `deletion`                                                                               |
| `indexed`     | a live head                                                                                                                                                                                                               | empty                                                                                    |
| the listing's | its source's last complete full listing recorded it unread: `excluded`, `ignored_label`, `creator_excluded` and `shared_channel` read `excluded`, `pending_notice` `pending`, `acl_stale` `withheld`, the rest `not_seen` | the unread reason, with its rule and `seen_at`                                           |
| `not_seen`    | none of these                                                                                                                                                                                                             | `not_listed`                                                                             |

Each `withheld` test is the one search applies before it serves a copy. A document in
the namespace is judged as a fetch by address judges it (`copy_freshness.withheld_for`,
then `kept` with `strict`): a copy is left out while its source's stamp is past the bound,
and a native source's document while its source is withheld under its deletion clock. A
mirror copy is judged by the rules the access plan uses (`source_access.copy_current`,
`listing_counts`): a crawl's listing counts only for its current generation, and a copy
of a source assigned to a worker subject is judged by its own access list, `withheld`
while the list's `checked_at` is older than that source's bound. Copy stamps, withhold
cards, their sources' clocks or the documents' tags that cannot be read answer 503, never
`indexed`.

`holders` lists every active keep-out entry that holds the address, oldest first, by id
and date, with `whole` false for an entry that keeps out only the person's turns of a
document that stays stored. Entries are read from the namespace's own, a mirror copy's
address included, since a person erasure writes one in each namespace it covers and none
in a mirror. Each address is looked up in the keep-out entries and the exclusion list
where a write tests it: a sync tests a copy at its stored address, suffix included, and a
worker's put tests a worker copy at its address in the namespace (`assigned_uri`),
without the suffix its mirrored source stores it under. An entry that names no document
answers `unrecognised`, never `not_seen`, since a document purged whole has no row left:
with what to give instead (the document's address, or a link pattern in the source's
spec), the native kind whose host the link is on when that kind's forms name nothing,
the sources that run a spec and read no link pattern from it (`sources_without_pattern`,
a declared pattern whose fixture check has not passed among them), and `more` when a
read by stored link reached its bound.

A match read per item, a mirrored source's document or a copy in the mirror, is shown to
a namespace admin in full only when the admin's access check admits a live copy of it, as
a fetch by address admits one (`ReadPlan.check`). The check asks no source: a copy past
its source's recheck age, which only a live recheck serves, is not admitted
(`ReadPlan.past_age`). Search also leaves out a copy shared org-wide or by link whose list
does not name the reader (`ReadPlan.discoverable`); locate does not, since an exact link
or address names the document as a fetch's address does.
Otherwise it answers its source, its kind and its listing state alone
(`catalog_card.visible_item`), the same whether or not Loom stores the item. A mirror copy
named only by its stored link is taken only once the check admits it, checked 64 rows at
a time as mirror search checks its candidates, so a copy the admin may not read changes
neither the copies shown nor `more`. With sign-in off a match read per item answers its
listing state alone. An admin is shown the shared unread rows of the namespace alone, as
the unread list shows them ([what Loom has not read](#what-loom-has-not-read)).

A failed read of a stored row, a keep-out entry, an exclusion list, an unread row, the
withhold state or the caller's access plan answers 503 with nothing partial: a keep-out list
read as empty would answer `excluded` as `not_seen`. So does a set of addresses held by
more than `erasure_keep_out_max_entries` active entries. Any other failure is a fault of
the build and answers 500.

The stored-link lookup reads `loom.documents` by `source_link`, within the namespace's
granules of the sort key's `(org, namespace)` prefix, which the `source_link_bloom` skip
index (migration 440) narrows; the index does not prune a part written before the
migration, whose granules of the namespace are all read until a merge rewrites it, and
each read stops after 10 seconds.
When many of a link's mirror copies are hidden from a caller, the
stream checks each of them before the caller's own copies fill the pool, so it can reach
its 10 second bound; the call then answers 503 rather than a partial answer.
Under the Postgres authority the lookup reads the ClickHouse projection, so a document
committed and not yet published is found by its link forms or its address, and by its
stored link once its delivery lands.

A call about one source (`source`, the command's `--source`) resolves only that source's
forms and link pattern, so a link of a kind the source does not read names no document
and no kind. It reads by stored link only that source's documents, and drops a match
whose head names another source. An entry whose every match is dropped that way, or an
address in another source's form (its copy address, or a copy stored under its suffix),
answers `unrecognised` with words that say so. An entry that names nothing of the source answers
words that speak of that source alone, since no other source's documents were read.
`loom knowledge source locate ENTRY... [--source NAME] [--json]` prints a line per
match; in the dashboard, a source's Coverage section holds **Check a link**, which sends
the entries with no `source`. The op's ledger row counts the entries (`out_entries`) and
the matches by state (`out_states`), never a link or an address. Beside each holder with
`whole`, **Let a document back in…** opens that entry's one-document Remove with the
match's address filled in ([words kept out](speaker-erasure.md#words-kept-out)); a holder
that keeps out only the person's turns has none, since that Remove would be refused.

### A repository's own documents in a collection

A repository's Markdown files are no source: the code ingest pass writes them from the
mirror it holds ([Markdown files as documents](../features/code-index/repositories.md#markdown-files-as-documents)).
Its option can name a collection instead of the trunk code namespace, and the pass takes
the place a source takes:

- The collection is checked as a source's namespace is (`sources.place_refusal`): a
  personal, inactive or unknown one takes no documents. `code.repo.set_documents` answers
  such a collection, and one the caller does not administer, as a missing namespace; the
  pass, finding it so later, writes and retires nothing and records
  `collection_unavailable`.
- In a collection the pass reads only its own addresses, `repo-doc:<repo id>:`, under its
  own actor, so it never retires a source's copies or another repository's documents.
  In the trunk, which belongs to one repository, it reads every address it wrote.
- A move between namespaces retires first and writes after, across passes when the
  budget runs out; the head row's `leaving` lists each (namespace, repository id) still
  to retire, so a cut pass resumes and the repository's removal waits
  (`DOCUMENTS_PLACED`). A move keeps no per-document setting: those settings belong to
  the namespace the document was in.
- Every branch of a remote writes the same addresses. A branch that stopped being the
  trunk drops from its `leaving` list a collection the trunk's head row names under the
  same id, and leaves one the trunk's option writes into alone until then, so it never
  retires the documents the trunk's pass wrote there.
- A document in a collection is placed: anchoring reads it as scoping no repository
  (`scope_via` `placed`), so no anchor, mark or automatic anchor follows it, and the
  repository's anchor switches keep governing only the documents that scope it.
- The repository's document set card follows the documents
  (`catalog_admin.repository_card`), so the collection's catalogue describes the set where
  it is read. The card moves in the same checked write as any card field the call sends,
  so a refused field moves nothing, and the repository's removal takes it back from the
  collection before the erasure of its namespace.

### A file a required suite holds

A file whose write a [required regression suite](regression-suites.md#every-write-of-a-document)
refuses is neither failed nor given up. The turn records it in the source's sync state
(`checks_held`, by file id): the file's revision, the address and the `content_sha256`
of the text it would have stored, the suite, its revision and what its results say. The
file is counted unconverted under `write_refused:CHECKS_REQUIRED`, the turn does not
fail and the stamp moves.

- **No fetch while held.** A turn that lists the file at the recorded revision counts
  it and goes on: no download, no conversion, no embedding call and none of the pass
  bound.
- **Release.** A turn of a source with a record reads the suites once for the recorded
  texts, with sequential consistency. A text that reads `satisfied`, or whose address
  no required suite covers any more, is released for that turn, and the turn lists
  every file: an incremental listing names only the files changed since the stamp and
  would never reach it. A release is not stored, so a turn cut before the file leaves
  the record and the next turn releases it again. A turn that reaches a released file
  drops its record, written or not: one listed with no address, one whose address
  another writer holds, one past the source's or the org's bound and one whose waiting
  passes are spent are settled as any listed file, so a file the turn cannot write
  does not make every later turn a full listing. Only a file held again, one waiting
  on a failed fetch or conversion, or one whose format's extractor cannot be read,
  which fails the turn, keeps its record. A read that fails releases nothing. A forced
  full sync does not release a held file.
- **An upstream change** drops the record: the file is fetched and written as any
  changed file, and held again under its new hash if the suite still holds it.
- **The bound.** The record holds 500 files. A held file past it is counted
  (`checks_held_over`) and not recorded, so a listing that names it fetches it again.
  A full and complete turn drops the records of files it did not see.
- **The status.** `sync.checks_held` lists the first 20 by address with their hashes,
  and `sync.checks_held_total` counts every one. A token narrowed below the namespace
  reads no state and no counts. A mirrored source serves neither field and holds no
  file: its documents live in its mirror, a namespace no token reaches, so no suite
  covers them.

Every kind of source holds the refusal the same way: the shared-folder store, the
project tracker, the page store and recordings through `hold_for_checks`, a transcribed
copy through the listing that reads its ended job ([source media jobs](#source-media-jobs)),
and a source read through the operator's worker by counting the copy refused and keeping
its stored text. `tests/unit/test_knowledge_source_sync.py` fails when a kind's write leaves the
refusal unhandled.

An assigned source's `knowledge.source.worker.put` answers the 409 to the worker, which
counts the document `failed`, sends no other put for it in the turn and goes on. The
put is recorded in the source's sync state, and the source's status lists it in the same
two fields ([a put a required suite holds](#a-worker-subjects-turn)). The worker sends
the document again when a listing names it: at the source's next full listing
(`LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS`), or sooner where the source lists
every document each turn or the document changes upstream.

### Which bound cut a turn

A turn that stopped before its end says which bound stopped it, in one word:
`sync.cut_reason` of `knowledge.source.list` and `inspect`. The word is one of five, and
it is empty when the turn ran to its end.

| Word            | Set when                                                                                                                                                               | What to change                                                                                                                                       |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `documents`     | The turn had handled the documents `LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN` allows.                                                                             | That setting, or nothing: the next pass goes on where the turn stopped.                                                                              |
| `time`          | The pass's time ran out (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`).                                                                                               | That setting, or nothing: the next pass goes on.                                                                                                     |
| `rate_limited`  | The store refused a request for its rate limit, or the source's upstream budget paused it past what the turn may wait, and the turn ended `rate_limited`.              | Nothing: the source is tried again by itself once `sync.paused_until` has passed.                                                                    |
| `reader_bound`  | A listing ended at a cap of its reader: a search the store answered in part, an item that listed nothing, or an assigned source's listing its worker stopped part-way. | The store's listing, or for an assigned source the turn bound its worker runs with.                                                                  |
| `absence_check` | An assigned source's full listing completed, and the turn's time ended before its worker found which copies the listing no longer names.                               | Nothing, or the turn bound, the profile filter or `max_documents`: [a held retirement](../guides/document-worker-as-a-service.md#a-held-retirement). |

The pass's bound leads: a turn the pass stopped answers `documents` or `time`, the first
of the two it met, whatever else the turn noted; a turn the pass did not stop answers
`rate_limited` when it ended so, and `reader_bound` when a listing was cut. The reason
is decided by the code that stops the turn, never read back from the text in
`sync.error`, and the dashboard's sync badge and its tip are built from it.

A source shown to every reader of its namespace answers the reason from its state row:
a turn writes `cut_reason` and the time it ended, `cut_at`, with its other counts, and
the list shows the reason only while `cut_at` equals `last_synced_at`, so the word is
always the last turn's. A source assigned to a worker subject answers it from its ended
turn: `reader_bound` after a listing that stopped part-way, `rate_limited` after a turn
that failed on a rate limit, `absence_check` after a turn whose last commit carried
`absence_cut` ([a worker subject's turn](#a-worker-subjects-turn)). The turn's end
writes that flag as `absence_cut_at`, the stamp it ended at, so a later turn ended by a
build that does not write the key shows no reason. A mirrored source and a registered
worker source answer none: neither shows a `sync` block that could hold one, and a
mirrored source's state row stores neither key.

The pass says the same of itself: `cut_reason` beside `cut` in its outcome is the first
bound that stopped it, stored in the `detail` of its `loom.worker_status` row and
printed by `loom knowledge sync` as the limit the pass stopped at. A pass that touched
private work records a code and no outcome, and a worker row read by anyone but a
platform administrator keeps at most the outcome's numbers and flags, so the source's
reason is the one to act on.

### A source's containers

A Slack source reads channels, a Linear source of project items reads projects, and a
GitHub source reads repositories and the boards its repository items select. Each of
these containers keeps its own entry under the `containers` key of the source's
sync-state `detail`, so one that fails holds only itself:

| Field                               | What it holds                                                                                                                                                                                                                                                                             |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `health`                            | `ok`, `failing`, `rate_limited`, `no_access` or `stopped`. Slack writes `ok`, `failing` and `stopped`; Linear writes `ok` and `failing`; GitHub writes `ok`, `no_access`, `rate_limited` and `stopped` for a repository, and `ok`, `failing`, `no_access` and `rate_limited` for a board. |
| `synced_through`                    | Every change in the container before this time is in Loom; empty before its first complete read.                                                                                                                                                                                          |
| `error`                             | A fixed code of why it is not `ok` (`http_503`, `not_found`, `archived`, `private_unattested`), never the upstream's text.                                                                                                                                                                |
| `health_since`, `failures`          | Since when it has had its health, and the turns in a row it was `failing`, `rate_limited` or `no_access`.                                                                                                                                                                                 |
| `first_seen`                        | When it was first recorded, kept through every change of health.                                                                                                                                                                                                                          |
| `failing_items`, `failing_item_ids` | Its documents given up on, after three failed passes or at once when refused or too large, and the first five ids in order.                                                                                                                                                               |

- **A failing container.** A Slack channel or Linear project whose read fails is recorded
  `failing` with the client's error code (`http_503`, `channel_not_found`, `not_found`),
  without the method or query it failed on. So is a channel of a members-access source
  whose members read fails (`unread`) or finds more than
  `LOOM_KNOWLEDGE_SOURCE_ACL_MAX_ENTRIES` members (`members_over_limit`), and none of its
  history is read. A GitHub repository the turn cannot read is recorded `no_access` with
  its state's reason (`http_404`, `private_unattested`, or `renamed` for one the
  installation lists under another name), and one a rate limit stopped is
  `rate_limited`, with that code, while the rate limit still ends the turn. Its position (a
  channel's `since` and `read_from`, a repository's stamps) and its `synced_through` stay
  where they were before the read that failed, and the other containers go on: a channel
  whose recent leg reached the present before a later leg of the same turn failed keeps
  that leg's time. The turn ends `ok`, with `sync.error` saying a container could not be
  read. It counts as incomplete: the failing container's copies are kept and the stamp
  stays where it was. A Linear turn then retires nothing, as its list is not whole; a
  GitHub turn retires nothing of that repository; a Slack turn still applies the other
  channels' deletions and retires the channels the source dropped. It still settles the
  sync request it served, a full one included, since the other containers were read: a
  container that keeps failing holds no request, and a channel a full request found
  failing is walked again on its own schedule. Unlike a complete turn that found nothing
  to write, it does not hold the source's next requested turn for a sync interval: the
  failing container was not read, so a request made once it reads again starts a turn
  after the request gap. The turn fails only when every container it could read failed
  (for GitHub, every repository of the source, withdrawn ones aside, one the turn did not
  reach by its last status), and then it keeps the first one's error and settles no
  request. `cut_reason` does not count a failing container: the turn was not cut, one of
  its readers failed.
- **A GitHub board.** Each board the source's repository items select is a container
  `board:<owner>/<number>`, named `<owner>/projects/<number>` (by its id until a turn
  first records it), recorded by the turn's board step from how its listing ended, with
  its status as the code: a listing that ended `ok` is `ok`, one that ended `failed` (the
  listing failed, or the link writer refused its links) or `too_large` is `failing`, and
  one of a board the installation cannot see (`no_access`) is `no_access`; one a rate
  limit stopped is `rate_limited`, with that code. Without the projects permission no
  board is listed: each is recorded `no_access` with code `no_permission`. A failed
  listing holds only the board's entry: the turn stays complete, its `sync.error` says
  nothing of it, and the stamp, the retirements and the listing of the source's documents
  move on, as a board's listing writes links and never a document. Two endings reach the
  turn: the missing permission adds `boards: organization projects read missing` to
  `sync.error`, and a rate limit ends the turn `rate_limited`, as a repository's does. A
  pass's turn lists every board as it reads the repositories, so a board whose listings
  end `ok` lags no more than the repositories. A turn a hint or a sync request starts
  between passes, at least `LOOM_KNOWLEDGE_SOURCE_SYNC_REQUEST_GAP_SECONDS` after the
  source's last turn, lists only the boards whose last listing (`tried_at`) started a sync
  interval before or longer (`source_sync.Pass.prompt`). So a board is listed once at each
  pass turn of its source, as the repositories are read, plus at most once a sync interval
  by request turns. Pass turns come a sync interval apart where one process syncs; with
  several workers pods ([where turns run](#any-namespace)), each pod's pass can turn the
  source half an interval after its last turn, or at once after a request turn. A listing
  past the installation's GraphQL budget is not sent: the turn ends `rate_limited`, and
  the source's turns wait until the budget's pause ends
  ([upstream budgets](upstream-budgets.md)). A board a turn did not list (`pending` behind
  a closed link write gate, a pass out of time, a request turn before its listing is a
  sync interval old, a turn a rate limit or a refused credential ended before its board
  step) keeps its entry, and one no item selects any more is dropped at the next turn.
- **Synced through.** A Slack channel's time is the start of the leg that reached the
  present, less the clock skew the leg allows. A leg cut short hands the days below its
  own to the walk; when the channel's `since` was older than those days (a channel that
  failed for days, then recovered), they hold messages Loom has not read, so the channel
  keeps its time until the walk has listed below that `since`. A Linear project's time
  is the start of the listing, and only when the turn handled every document the
  listing found. A GitHub repository's time is the start of its listing of changes, less
  the stamp's margin, once that listing reached its end with no issue waiting, and a
  GitHub board's the start of its last `ok` listing, less the same margin. A
  container in which a document waited this turn, short of the give-up count, keeps its
  time: that document is not in Loom yet. Once the document is given up, the container
  advances on its next complete read.
- **Not reached.** A channel that a turn's legs did not reach, or a repository the turn
  did not read, keeps its entry as stored, its health included. One the source has that
  no turn has reached yet is recorded `ok`, never read, and named by its id until a turn
  reads its name. A turn whose follow or propose item was not resolved, or read only part
  of the app's channel listing, keeps the channels those items read among the source's,
  so it drops only a channel item the source no longer holds.
- **Stopped.** A channel that turned private, was shared with another organisation, was
  archived or deleted, or that the app was removed from is `stopped`, with its status as
  the code, and so is a repository withdrawn from the installation (`withdrawn`). Every
  surface leaves it out of the source's time, so it never holds the source behind. A
  channel the app was removed from still fails the turn, as the step that fixes it,
  inviting the app back, is the administrator's. An archived channel is looked up every
  turn, since it can be restored; a turn whose lookup of it fails records it `failing`,
  as it cannot tell whether the channel reads again.
- **The source's time.** A source with containers is synced through the earlier of its
  `last_synced_at` and the earliest live container's time. A container never read whole
  counts from when it was first recorded (`first_seen`), however often its health
  changed since. The source's health (a read's coverage, the lagging container, its
  Health → Sources row) and its catalogue card use that time, so a source whose one
  channel lags reads `behind` once that channel passes the bound, while its status stays
  `ok`. The freshness gauges date it the same way: it counts in
  `loom.knowledge.source.behind` for its kind, and `LoomSourceSyncBehind` fires for that
  kind, with no source or container label. The card's content clock runs from that time
  too, its last turn taken as the last that ended `ok`, not from the last complete turn,
  which a failing container keeps from moving while it fails, however recently each
  container was read; a failed turn moves it no more than it moves the last complete
  turn. A mirrored source's entries are under its mirror, which its card reads for a
  platform administrator; its namespace row, which a read's coverage and every other
  reader's card read, keeps their earliest time (`containers_synced_through`), a time
  with no name or id, so every surface reads it `behind` at the same time.
- **Surfaces.** `knowledge.source.list` and `inspect` answer `sync.containers` (at most
  50: failing ones first, then the one synced longest ago, stopped ones last) and
  `sync.containers_total`, and name the container past the freshness bound longest in
  `sync.lagging_container`; `knowledge.source.list_org` names it in each row's
  `lagging_container`, by the same rule and bound. A Linear project is named by its id,
  because the turn reads no project name, a GitHub repository by its `owner/name`, and a
  GitHub board by `<owner>/projects/<number>`, its address after the scheme, or by its id
  until a turn first records it. The health line of `loom knowledge source list` ends with
  the container behind longest. The dashboard shows a table of the containers in the
  source's details and a `Behind:` line on its Library → Sources row and in the State cell
  of its Health → Sources row. A mirrored source shows none of them, as it shows none of
  its counts.
- **Failing items.** Each turn records each document's container (the project that
  listed it, or the channel or repository its file id names), and the record counts the
  `file_waits` entries given up on under their container; the map keeps its one entry
  per document. A container the turn did not record `ok` (one that failed, stopped or
  was not reached) keeps its stored count.
- **Other kinds.** Google Drive and Notion list a source as one stream, a changes feed or
  a search, and a failing document already holds their stamp only until the give-up
  count, so they have no container to keep apart. A Linear source of team or workspace
  items, a recording source and a source a worker syncs report the turn as a whole. A
  Linear source updated from projects to team or workspace items drops its project
  entries, and their earliest time on a mirrored source's namespace row, at the update
  and at each turn: no turn would move them again.

### What a quiet turn asks of the upstream

A quiet turn is a turn of a source that already completed one, with no request waiting,
no full listing due and nothing changed upstream; it writes and retires nothing. For a
registered worker source, whose copies are asked for only when due, it is the turn at
which every stored copy is due and unchanged. Every source is listed on every pass, so
the requests of a quiet turn decide how many sources one pass reaches.

The sources one pass polls are derived from that count and the defaults. A pass starts no
source after three quarters of `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`; mirrored
sources have the first third of that time and the others the rest, 150 and 300 seconds.
Each request is allowed one second to answer plus the spacing of its upstream's
documented rate, or the pause its client keeps between one walk's pages. The result is a
floor for sources of one credential in one process, counted on scripted upstreams: it
measures no store's latency.

| Source                                                         | Requests in a quiet turn | Sources one pass polls | Against a namespace's quota                                     |
| -------------------------------------------------------------- | ------------------------ | ---------------------- | --------------------------------------------------------------- |
| `gdrive`, one folder holding one document                      | 1                        | 176                    | covers the 8 shared and crawl sources a namespace may hold      |
| `notion`, one page and one database of two pages               | 3                        | 74                     | covers the 8 shared and crawl sources a namespace may hold      |
| `linear`, two projects with one document each                  | 2                        | 100                    | covers the 8 shared and crawl sources a namespace may hold      |
| `recording`, one meeting with one recording                    | 2                        | 150                    | covers the 8 shared and crawl sources a namespace may hold      |
| `recording_users`, a `recording` source reading three people   | 4                        | 75                     | covers the 8 shared and crawl sources a namespace may hold      |
| `slack`, one channel the app is in                             | 3                        | 45                     | covers the 8 shared and crawl sources a namespace may hold      |
| `github`, two repositories with one issue each                 | 4                        | 43                     | covers the 8 shared and crawl sources a namespace may hold      |
| `crawl`, one person with one document                          | 15                       | 5                      | below the 8 shared and crawl sources a namespace may hold       |
| `snapshot`, a registered worker source with two copies         | 2                        | 75                     | covers the 64 connected and worker sources a namespace may hold |
| `selected_refresh`, a registered worker source with two copies | 3                        | 50                     | below the 64 connected and worker sources a namespace may hold  |
| `assigned`, one listed document its worker does not upload     | 3, and 5 Loom operations | 8 turns in one run     | covers the 8 sources one claim reads                            |

A crawl source's count holds its directory and delegation calls as well as the store's.
A `recording` source read by scope (`recording_users`) sends the token exchange and one
listing of the days since its last listing for each person it reads, so its count is one
more than its people: at three people a pass polls 75 such sources, and at 500 people one
turn holds 501 requests. With `summaries` on, each person's window also sends the
summaries listing.
A `slack` source's count is its token check, one page of the app's channels and one page
of the channel's last three UTC days (leg 1); the token check has no documented rate. An
[archive import](#archive-import) asks the upstream nothing beyond the turn's channel
statuses and the author names a rule compares, which live sync looks up too.
A `github` source's count is the installation's token, one page of the repositories the
installation reaches and one page of issues updated since the last turn for each
repository: two more than its repositories while that page of 100 names every one of
them, and one more for each further page of the listing or each repository a listing
that stops early leaves to be looked up. The token request has no documented rate. Each
board its items select adds one GraphQL query for each 100 of the board's items to a
pass's turn, and to a turn a hint or a sync request starts once the board's last listing
is a sync interval old. A source with an item that sets `pulls` also ends the turn with its
[revalidation](#revalidation) pass, which reads again each stored open pull request whose
copy is due.
A `selected_refresh` source's count holds the one call that asks its source worker which
resources the server named as changed
([change notices](mcp-source-worker-boundary.md#change-notices)).
No pass polls an assigned source: its worker subject runs its turns, and one run of the
worker starts at most 8.

### Revalidation

Some kinds list or feed changes in a way that cannot report a deletion, a move, or an edit
to a child record that leaves the parent's revision alone. Such a kind has a
revalidator (`server/knowledge/app/revalidation.py`), as `github` does for its
[open pull requests](#a-github-source), and each turn of one of its sources
ends with a revalidation pass: the turn's last phase that reads the source's items upstream,
inside the turn's sync gate and on the turn's [upstream budget](upstream-budgets.md).
After it run the [links catch-up](links.md#writing-links), which fetches nothing, and,
for a kind that reports a tenant, the
[tenant question and overlap count](#covered-items-and-duplicate-registrations). The pass
runs only after a turn that ended `ok`, while neither the turn's document bound nor the
pass's time bound is reached, and only for a source whose items ask for a re-read
(`Revalidator.reads`: for `github`, a repository item that sets `pulls`). A mirrored
source runs none.

- **What it hands over.** The pass reads the source's copies in address order from where
  the last pass stopped, 500 addresses a read and at most 40 reads a pass, so a source
  full of young or unselected copies costs one turn 20,000 copies scanned at most. It
  hands the revalidator up to `LOOM_KNOWLEDGE_REVALIDATE_ITEMS_PER_PASS` copies (1,000,
  at most 20,000; 0 turns the pass off) that are due and that the revalidator selects.
- **When a copy is due.** Its last write, when its live version's text was written, and
  its last check are both at least `LOOM_KNOWLEDGE_REVALIDATE_AGE_DAYS` (7) old. The pass walks
  the source in rotations, each a walk of every address over as many passes as it takes,
  and keeps one mark per pass: the address the pass is done with and the time the pass
  started. The previous rotation re-read an address no later than its first mark at or
  past the address plus `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`, the longest a
  pass runs, so that bound is never early and no copy is re-read within the age of its
  check. A rotation keeps at most 24 marks; past that it drops every second one and
  keeps the last, which only makes the bound later.
- **Oldest-checked first.** Each rotation visits the addresses in the order the previous
  one did, so the next due copy is the oldest-checked one left, and the first copy
  checked within the age ends the pass. A new rotation starts once the age has passed
  since the previous one started. A copy written after the previous rotation passed its
  address waits while it is young and is re-read in the next rotation, so with enough
  budget each copy is re-read within twice the age of its last check or write.
- **Budget and time.** The revalidator draws each upstream call from a scope of the
  pass's own on the turn's budget. The pass checks the turn's bounds before each page it
  reads, and the revalidator before each copy. A budget store that stops answering
  during the pass ends the pass `rate_limited` and leaves the turn's status as it was;
  one that stopped answering during the turn ends the turn
  `upstream_budget_unavailable`, and no pass runs. The pass gets only the time
  the turn left, so a source with a backlog revalidates once its turns have caught up.
- **What the revalidator answers.** It works through the copies in the order given and
  says how far it got, from the first: `checked`, of which `changed` it wrote again,
  `skipped`, `gone` and `moved`. A copy is `gone` only when the upstream answered 404 or
  410 for it; a 401, a 403, a 5xx, a timeout, a rate limit or absence from a listing is
  never `gone`. A changed child record is written through the kind's own write path as a
  new version, with the turn's provenance. A write refused for that copy alone (another
  writer holds the address, the exclusion list names it, a required suite holds the new
  text, the write is invalid) is recorded as the sync records it for one item and counted
  `skipped`, so one copy cannot hold the rotation in place. A rate limit, a budget
  refusal past the scope's wait or a budget store that cannot answer ends the call
  `rate_limited`, and the turn's bounds end it `deadline`.
- **What a complete pass applies.** Once the revalidator has gone through every copy it
  was handed, the pass applies its reports in address order. First, for each copy it
  reported `moved`, already written at its new address, the new address takes a `moved`
  alias of the old address and of each address the old one had moved from
  (`item_links_write.record_move`), as a sync's own move check gives it
  ([items and links](#items-and-links)). Retiring the old address retracts every alias
  its copy owns, so a link that names an earlier address reaches the item only through
  these. Before every replica runs the link writers, no alias is written. Then the pass
  retires each copy it reported `gone` and the address each moved copy left. Each
  retirement is decided by `lookup`, as a sync's own move check decides the
  retirement of the address an item left: a copy that is no longer the source's is left
  alone, and a copy a legal hold covers, or every copy while the holds cannot be read,
  gets a deferred `store_retired` record instead, which the release leg retires once the
  holds allow it. A copy whose retirement already waits on a hold gets no second record,
  so a held copy read again in a later rotation writes none. Only a `store_retired`
  deferral of the source that the release retires counts as waiting: a removed source's
  `source_retired` one and one older than the address's head are cancelled by the release,
  so that copy gets a new one. Only the records of the held addresses are read to tell.
  The held copies are deferred and the others retired a page at a time, the turn's bounds
  asked before each page and each retirement. The source is read again before the first
  alias or retirement, so one removed during the re-reads retires nothing. A copy is
  retired only by that per-item answer, never for being absent from a listing.
- **What a partial pass keeps.** A pass the revalidator ended early applies no `gone` and
  no `moved`, not even for the copies before the stop: a stop often follows an auth or
  rate failure the revalidator may have misread. Its cursor moves only over the copies it
  got through that it reported neither, so the first copy it reported or did not reach is
  handed first next time, and a later complete pass applies it. A pass the turn's bounds
  stop before a page read still hands over the copies it picked, and the revalidator ends
  it as above; one that picked none moves the cursor over every page it read. A complete
  pass whose alias writes or retirements the turn's bounds stop keeps its cursor before
  the first copy it did not apply. So does one whose alias write for a move fails: it
  logs the source's id and the error's type, retires only the copies before that move,
  and the next pass starts on it. Each is recorded `partial`.
- **Fewer copies after a stop.** The pass hands at most the rotation's `take`, the
  setting's count when it holds none, and sets the next one by what ended it
  (`domain.revalidation.next_take`): a pass stopped the same way every turn would never
  complete, and so never retire a copy. A pass done with none of its copies stopped on
  the first, a copy it reported, and the next pass starts on that copy, so it must leave
  room to apply the report. A retirement draws no budget but spends the turn's time: after
  a budget stop the next pass hands what this one got through, after a time stop half.

  | What ended the pass                                       | The next `take`                                             |
  | --------------------------------------------------------- | ----------------------------------------------------------- |
  | Nothing: it completed                                     | Twice `take`, 50 at the least                               |
  | A move's alias write that failed                          | `take`                                                      |
  | Any stop before the revalidator's first copy              | `take`, 50 at the most                                      |
  | The rate or the budget, done with none of its copies      | The copies the revalidator got through                      |
  | The turn's bounds, done with none of its copies           | Half the copies the revalidator got through, 1 at the least |
  | The turn's bounds on the alias writes or retirements      | The copies before the first not applied, 50 at the least    |
  | The turn's bounds, the rate or the budget on the re-reads | The copies the revalidator got through, 50 at the least     |

  The first row that matches applies. A `take` that reaches the setting's count is
  stored as none, so a raised setting applies at once.

- **Failures.** A failure that is not one copy's, such as a store failure other than a
  move's failed alias write, is logged with the source's id and the error's type,
  counted as `error` with what the pass did before it, retirements on earlier pages
  included, and leaves the rotation as stored; the turn's status stands, and the next
  turn tries again.
- **State.** The rotation is kept in the source's sync state under `revalidate`: `after`,
  `rotation_started_at`, `marks`, the previous rotation's start, end and marks, `take`,
  and `last`, the last pass's outcome (`complete`, `partial` or `error`) with its counts:
  the revalidator's; `retired` and `relocated`, the gone copies and the moved copies'
  old addresses the pass retired; and `held`, the copies of either kind whose retirement
  it deferred until the legal holds allow it, which stay live. It holds addresses and
  times, never text; a key it does not know is kept as stored. `knowledge.source.list`
  and `knowledge.source.inspect` show it as `sync.revalidated`: when the rotation in
  progress started, when the previous one ended, the last pass's outcome, the copies the
  upstream answered for, read again, missing or moved (`last_checked`, never a copy the
  revalidator skipped), those it retired as gone (`last_retired`) or moved
  (`last_moved`), and those whose retirement it deferred until the legal holds allow it
  (`last_held`); null before the first pass and for a mirrored source. The dashboard's
  source details show it as one Revalidation row, which names the deferred copies apart.
  One `info` line per pass gives the counts and no address, and
  `loom.knowledge.revalidation` counts the outcomes by kind
  ([telemetry](../features/observability/telemetry.md#backlogs-and-process-state)).
  Each statement of the pass, the revalidator's writes included, carries the turn's
  `log_comment` with ` knowledge.revalidation` appended as its fourth word, so
  `splitByChar(' ', log_comment)[4] = 'knowledge.revalidation'` finds them in
  `system.query_log`, a statement digest or call site appended after it included
  ([query attribution](clickhouse.md#query-attribution)).

A kind's revalidator is the `REVALIDATOR` of the module `revalidation._MODULES` names for
the kind, imported when a pass first asks for it: an object that has `kind`,
`reads(src)`, `selects(copy)` and `revalidate(src, copies, run)`. Each
`RevalidationCopy` carries the copy's address, item id, revision, link, when its live
version was written and the string values of its metadata, never its text.
`run.turn` is the turn's record, which the kind's write path takes, and `run.cut_by()`
names the turn's bound once it is reached.

### A source past its deletion bound

A namespace admin can set the deletion action of a source shown to every reader of its
namespace to `withhold` (`deletion_lag_action`,
[the admin's choice](source-contract.md#the-admins-choice)). While its deletion clock is
past its bound ([the withhold action](source-contract.md#the-withhold-action)), its
documents are left out of every served read, as a worker's copies are past their withhold
bound ([copies of a connection nobody verified](#copies-of-a-connection-nobody-verified)):
a search, grep, a list, a page of hits, the read of one document, the documents
`knowledge.inspect` names and `knowledge.source.inspect` lists, the worklist and the
agents' drafts. A document is the source's when its stored rows carry the tag
`source:<name>`. The rows are not changed, so the documents are served again once a full
listing brings the clock within its bound. With `flag`, the default, the clock shows
`behind` and the documents are served. A mirrored source or a worker copy follows its own
rule, and the action leaves it out.

A process reads a namespace's withhold cards, with their sources and the sources' newest
clocks rows, beside the copy stamps but apart from them, keeps the answer for 30 s, and
judges each clock on every request. Requests that miss the same namespace at the same
moment share one read. A card applies on every process, the one that wrote it included,
within 30 s. While a withhold applies in a namespace, a statement over its documents
leaves the source out by a subquery over the documents table, and a read of named
addresses reads their tags once for the list. A search of the namespace scans instead of
reading the vector index, and the vector leg names it in `skipped` as `filtered`, which
costs more CPU for each search.

A read that cannot learn what is withheld leaves documents out rather than serve them,
keeps nothing of it, and its `degraded` notes say `knowledge: source_withhold_unread`:

- **Cards.** A card read that fails answers a namespace from its last answer up to 600 s
  old; a namespace with none leaves out every document that carries a `source:` tag.
- **Sources.** A registry read that fails withholds every source whose card says
  `withhold`.
- **Clocks.** A clocks read that fails withholds every live native source whose card says
  `withhold`; a mirrored source, a worker copy and a removed source stay out of it.
- **Tags.** A tags read that fails leaves out every address it asked that is no copy
  address.

A reader to which a missing address means a deleted document, such as
`knowledge.access.explain` or the head read of a stored reference, refuses instead for an
address that is no copy address in a namespace whose card read failed with no last answer,
or whose registry, clocks or tags read failed. Copy stamps that cannot be read leave out
copy addresses alone, as they always do.

### A source past its acknowledgement deadline

A source read by every reader of its collection that lacks the acknowledgement or the
declaration it needs ([acknowledging a collection-wide
source](../features/knowledge.md#acknowledging-a-collection-wide-source)) holds its
deadline in its options (`ack_due_at`), and from it is withheld the same way. The deadline
is stored, never computed by a process, so every replica and every restart judge one
value: a source stored due before every live process kept acknowledgements holds none
until the first pass of the always-on retirement worker after that stamps it at now plus
`knowledge_collection_wide_ack_grace_days`, under one cluster lease and the source's
sources lease, rereading the row first, so two replicas' passes store one deadline and a
second pass changes nothing. Every source a pass reads moves its place past it, stamped,
not due or of an org the registry refuses alike, and a pass checks its budget only once
it has moved past one, so every pass moves on however slow its reads. A pass its budget
cuts leaves its place in the worker's stored cursor, beside the queue's and the copy age
scan's, and the next pass reads on from it. Every pass then counts the sources due soon
and those withheld within a share of its own, however far its stamps went. The withhold
read above also reads a namespace's native
sources holding a deadline, kept and shared with the cards and failing the same way, and
each request compares the deadline with its clock: a native source past it is left out by
its `source:` tag, and a source assigned to a worker by its copy addresses, read from the
copy stamps, whose failure rule it shares. So a withhold read that fails judges native
sources from the namespace's last answer, up to 600 s old: a deadline it holds still
withholds on time, but a source stamped due at once since it was read, by a grant or an
update, serves on that process until a read succeeds or the answer expires, while copy
stamps that cannot be read leave a worker source's copies out. Neither is counted in a coverage total; a read
names each withheld source by its name and collection in `coverage.source_withheld`, and
nothing it holds. The same reads give a search each source due with a deadline still
ahead (`Withheld.due`), which it names in `applied` by its collection, name and deadline,
so a reader learns a source is about to stop serving at no read of its own. A withheld
source's deletions still apply and nothing new is stored or
mined: a native source's sync turns still list it and retire what its upstream dropped,
but leave each new or changed item unfetched (`sync_item`) and write nothing
(`write_document`), and derive no links; a worker's uploads of it are kept out while its
deletions apply; decision mining starts nothing. A withheld source's cursor still moves
on, so the write that ends the withhold (an acknowledgement, a declaration, an assignment
or a grant's renewal) asks first, under the same sources lease, for a full sync that only
a turn started after it answers (`collection_wide_ack.resume`): a native source fetches
what changed meanwhile, and a worker's next full turn sends again each item it kept out.

### A paused source

A namespace admin pauses a native source with `knowledge.source.update` (`paused: true`)
for a rollback or an incident: while the flag holds, Loom starts no sync turn, probe,
live read or source media job run of the source, except for the calls named after the
list below, and the copies already written are served as their clocks allow. The flag is
one key of the row's `options_json` (`sources.PAUSED`), written only as true, beside a
crawl source's selectors as the discovery switch is, so every process reads it from the
registry read it already makes: the sync pass's work list, a prompt turn's fresh read and
a read's coverage projection. No statement is added per turn.

- **Turns.** The sync pass leaves a paused source out of the sources it turns
  (`source_sync._usable`), and a turn whose fresh read under the sources lease finds the
  source paused since the pass read it does not start (`NotDue`). A turn already running
  runs to its end within the pass's budget. A prompt turn's start clears the marker of a
  paused source with no turn.
- **Requests.** `sync_now` refuses a paused source (`SOURCE_PAUSED`, 409). A verified
  change notification, a fresh read that found an item changed, an item update or an
  archive import records its request in the sync state as it does for any source, and
  `start_soon` writes no marker, so the request waits. The resume marks it for the
  request worker under the sources lease, and the first pass after the resume turns
  requested sources first too.
- **Other upstream calls.** The probes, the store check and the turn backfill leave the
  source out of their candidates, and the change-notification renewal skips its
  channels, which lapse and are watched again by the first renewal after the resume. A
  pass that read its candidates before the pause landed may still ask the source once.
- **Media jobs.** A source media job reads no media and writes no copy while the source
  is paused: each run waits `source_busy` with no attempt spent, and the first run after
  the resume goes on ([source media jobs](#source-media-jobs)). A run that opened its
  media before the pause streams it to its end, and its copy waits for the resume.
- **Live legs.** A live search leaves a paused connected source out and answers it
  `unavailable` when the request names it; a fresh read answers `unavailable`
  (`fresh._reread`, after every refusal of the read and after the source's exclusion
  rules, which read only what Loom stored, so another person, a read for an audience, a
  copy whose reader reads no access list and a copy a rule removes still read
  `not_permitted`, `no_binding` or `excluded`, as for an unpaused source). So a
  permission recheck serves the hit as last synced and names it in
  `recheck_unavailable`, and a copy past the source's recheck age is withheld as
  `recheck_unavailable`, as for a source that gives no answer. A live leg is an upstream
  call like a turn's, and a pause is used when the upstream must not be called.
- **Copies.** A pause stops no clock, and a paused source takes no listing. A mirrored
  source's copies are served only while its last listing started within
  `knowledge_source_acl_stale_seconds` (`ReadPlan.listing_current`), so a pause longer
  than that withholds them until the first listing after the resume; the pause's answer
  says so with `copies` `withheld_after_acl_bound`. A namespace source's copies follow
  its card's `deletion_lag_action` once its last complete listing passes the deletion
  bound, and the catalogue's clocks still raise its `deletion_lag` contract incident.
- **State.** A pause and a resume change the registry row alone: the sync state, its
  cursors, the waits of its files and any request stay as they are, so the first turn
  after the resume goes on from the stored cursor. The health rule reads the source
  `paused` with no bound (`coverage_state`), list and inspect answer `paused: true`, and
  the freshness gauges leave it out.
- **Governance.** A pause and a resume are a namespace admin's, sent alone
  (`paused_alone`, or the other change's own reason when it is one set alone), and a
  crawl source's need its current operator too, as every change of one does. The row's
  governed write records the field `sync_paused`, a pause as restrictive and a resume as
  widening, and the update's audit row names `paused`. A connected item update writes
  over the row it reads under its publication guard, so a pause stored during its probe
  is kept.

An act that names the source (an item update's probe, `check`, `push_configure`, a
credential rotation's probe) calls the upstream as it does for any source. So does a
speaker erasure's preview (`erasure.speaker_preview`), which looks up a person's chat
member ids with a paused Slack source's token, since an erasure must not miss a person's
messages for a pause; its calls draw on the budget of a source not paused when one holds
the same token. A worker source keeps its own pause in its registration or assignment
([a worker subject's turn](#a-worker-subjects-turn)).

### A source of another environment tier

A source may carry an environment tier (`tier`: `production`, `staging` or
`development`), and one with none takes the deployment's (`LOOM_ENVIRONMENT_TIER`). A
source whose tier differs from the deployment's with no override for the pair is held
([environment tiers](security.md#environment-tiers)): every sync turn of it ends
`blocked` with `tier_mismatch` before it reads anything, a connected source's credential
refresh included (`source_tiers.hold`, the first step of `_kind_turn`); each run of its
source media jobs waits `source_busy` before it reads the media or writes the copy
([source media jobs](#source-media-jobs)); the change-notification renewal skips its
channels, which lapse as a paused source's do and are watched again by the first
renewal once the tiers agree; a worker's claim skips it and
names it in `attention` with `blocked` and `tier_mismatch`, taking no lease; and when the
deployment's tier changes, an upload or commit on a claim taken before releases the turn's
lease and answers `CLAIM_LOST` with `reason: tier_mismatch`. A `knowledge.source.update`
of the tier rewrites the row, which ends an open claim as any registration rewrite does
(`CLAIM_LOST` with no reason), and the next claim names the held source in `attention`.
`tier_mismatch` comes first among the blocked reasons, and every turn checks it, so it
clears at the first turn after the tiers agree. `knowledge.source.list` and
`knowledge.source.inspect` show a held source `blocked` with `tier_mismatch` whatever its
stored state says, a worker source's included, with its `tier` and `tier_check`; a source
with no tier on a deployment with none answers neither key. The sync pass over every
source counts the held ones in `loom.knowledge.source.tier_held`; a held turn is no failure
of the pass, and a held source is left out of the freshness gauges that
`LoomSourceSyncBehind` reads, as a paused one is.

### Quoted pages

A source Loom syncs into its namespace, or one assigned to a worker subject, may quote
the pages its items link to from hosts a namespace admin lists
([unfurling links](../features/knowledge.md#unfurling-links-to-allowlisted-hosts)). The
option is a column of the source's controls row
(`knowledge_source_controls.unfurl_json`), read raw: a value this build cannot read
unfurls nothing and blocks nothing else of the source. A sync turn's writes apply it
from the turn's gate (`Gate.unfurl`), a worker's put and put batch from the controls the
turn reads once for its secret policy; a put batch unfurls the entries it is about to
write, its issue and email threads included, under one deadline for the call, taken at
its first fetch, and an entry whose fetches would end past it answers `not_attempted`
with every entry after it. A put of text, of an original, of a transcript or of an issue
or email thread, and the media job that writes the transcript of a worker's audio or
video original, quote through the one copy write (`source_worker_turns.write_copy`),
which leaves alone the links in the passages an extracted file hid. A put that writes an
original's copy again under a new title or tags sends the item's own text, the part
before the pages, and quotes its links again as a text put's are. Every path checks the
item's own text first: a sync turn runs the keep-out over it before any fetch, and under
a `refuse` policy the screen too when it links to a listed host, as a worker's put
screens and keeps out the upload first, so an item kept out or refused fetches nothing.
A link on a listed host that the screen would edit is never fetched, nor named by a
section.

Each quoted page is appended after the item's text, so the item's hidden passages, turn
map and description keep their offsets. The write records the sections in the row's
`documents.unfurl_json`: `item_sha256`, the hash of the item's own title and text that
the writer's unchanged check compares, as the screen left them for a worker's put and as
converted for a sync turn, whose reconversion check reads the text before any screen;
`content_sha256`, the hash of the stored text the ranges are over; `row_sha256`, the row's
`content_sha256` column when it was written; each section's URL, read time and range; and
the links skipped by outcome. The secret screen reads the whole text again, under the
source's policy with `refuse` masking (`screening.masking_policy`): the item's own text
has already passed the policy as it stands, and a value in a page the item's author did
not write keeps no item out. The ranges are moved through the screen's edits. The item's
original (a converted file's bytes) is dropped only when the screen of the item's own
text changed it (`screening.quoted`): the original holds no page, so a value masked or
held, or a link unsigned, in a page keeps it, and a stored copy's original is carried
over. A person erasure's keep-out reads each page as fetched, before any screen, on every
path (`Suppressor.held_pages`): a page that writes a form of a person an entry erased the
document whole for is not quoted and counts `failed`, and the item, whose own text the
keep-out read first, is written without it. The pages are read against the entries that
check read, so they cost no read of their own. A page is text the item's author did not
write, so it keeps no item out, as a value in it refuses none, and a stored item is never
retired for a page its link pulled in. A reader ignores a value whose `content_sha256`
is not that of the row's text, so a value an older build carried over new text is never
applied; a worker's unchanged check compares the upload with `item_sha256` only while
`row_sha256` is the row's, so an item whose own text did not change is not fetched or
written again, whatever the option says now. A source's write states the sections it appended, none when it
quoted no page, so a copy written with the option off, or after its item dropped a link,
keeps no page its item no longer quotes. A rewrite of the same text (a reindex, a
rechunk, a resend) keeps the sections, and a held value's release or purge moves them
through its edits. A person's edit, which comes with no edit map, is read as one change
between the longest prefix and suffix the two texts share, so edits in several places
are one change from the first to the last: a section before it is kept, and one after it
moves by the change in length. A section the change reaches into keeps its start when
that is before the change, else starts where its header line now stands, and is dropped
when its header is gone; the section before a dropped one, when it runs through the
change, takes in what is left of it. With no such section, what is left of a dropped one
after the change stays a section of that page: the text the two share at their ends
cannot tell a page's rest from text the writer's new text happens to end with, so the
doubt keeps it external and its links leads. A section is then kept only while the text
still names its page, by its header line or by a link in the item's own text before the
first section (`Sections.named`): a block an edit left under its header stays external
whatever became of the link, and the rest of a page whose header and link are both gone
is the writer's text. A speaker erasure, a retention cut and an attribution opt-out
rewrite the turns with the sections moved the same way (`speaker_text.remove_turns`),
and cut the block of each page whose link only the removed turns stated, its header line
and URL with it (`unfurl.rewritten`): the link a person wrote and the page it pulled in
go with their words. A page the item's own text no longer linked before the rewrite, a
block an edit left under its header, is no removed turn's and stays. The sections kept
record no `item_sha256`, since the item's own text is no longer the one they were quoted
for. An instance import carries them with the row.

The chunker cuts at every section edge (`hidden_text.row_ranges` holds them), so a chunk
is wholly inside one section or outside all: a chunk inside one is stored with
`source_class: external` and the page's URL and read time in its metadata. The parse
record, the anchors and the headings see the sections blanked. The derive runs the
source's contributors over the text a read serves of the item with the sections
blanked, and block rules over the stored text with them blanked. The two contributors
that read references in the text, the stated URLs and the reference extractors, also
read the sections alone, with no tags or metadata: a link found there is a lead, never
strong, and one the item's own text states keeps the item's; the sections' aliases are
dropped.

### Source media jobs

A recording source with `transcribe: true` and a Drive source whose `include` names
`audio` or `video` never fetch media in their turn. Every turn counts the source's items
with a job still open as its `pending_transcription` (`ingest_jobs.open_media_items`, one
count by the source's job address prefix that reads no job, through the open jobs' index
`loom.knowledge_jobs_open` under the Postgres authority), so an item queued by an earlier
turn counts until its job ends; a turn that fails before it counts keeps the stored count,
and a mirrored source's row keeps showing `pending_transcription`. A turn that lists a
media item reads the source's latest job of each item
(`ingest_jobs.latest_media_jobs`, by the same prefix, through
`loom.knowledge_jobs_by_source` under the Postgres authority) in pages of the lowest job
addresses, at most `LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS` a page: the first page once, and
the next ones only when a listed item's job address sorts past the last one read, so every
item is judged by its own job. Then for each media item whose transcript is not written:

- **Counts it and fetches nothing** when no transcriber takes the format (`no_extractor`).
  A file whose listed size passes `LOOM_KNOWLEDGE_STT_MAX_MEDIA_BYTES` is given up
  `too_large`, a recording's as a Drive file's.
- **Leaves it pending** while the item's job at the listed revision is open. A job of an
  older revision does not hold the item: a job of the new one is queued beside it, and
  since the queue runs one address's jobs in order, the older one ends first
  (`source_changed` or `superseded`).
- **Gives it up** on its revision as `transcription_failed:<code>` once its job at that
  revision failed or was cancelled, until `media.resubmits` queues it again: a job past
  a bound (`too_long`, `too_large`) once the operator raises that bound above the one the
  job met; one of a terminal code (`no_speech`, `corrupt`, `format_mismatch`,
  `secret_refused`, `write_refused`) never at that revision; any other at a full listing
  24 hours after it ended. A Drive file that changed during its job (`source_changed`)
  is listed at its new revision, so the next listing queues it at once; a meeting's
  revision is its start, which a change at the store does not move, so a meeting whose
  job ended `source_changed` waits for that full listing. Ended jobs expire, while the
  source's sync state keeps the reason the item was given up with: a terminal code there
  keeps the item given up with no job, and any other code whose job expired is queued
  again at the next full listing.
- **Records it held** when its job at the listed revision ended `checks_required`: a
  required regression suite held the copy's text. The job keeps the suite's entry in its
  media record (`media.held`), and the listing records it as a turn records a held
  write (`hold_entry`), so the source's `sync.checks_held` names the address and
  the `content_sha256` results are recorded under, and later turns skip the item with no
  job. Only a listing that names the item reads that job: for an unchanged item, the
  next full listing. A turn that reads the suite's release (`_read_held`) lists in full
  and queues it again, and the new job transcribes the media again: the ended job's
  transcript is swept, and no op serves it. A transcriber that gives other text gives
  another hash, which the suite holds again, so results recorded for the listed hash
  release the item only when it transcribes to the same text; a suite that stops
  covering the address releases it whatever the text.
- **Keeps the stored copy** when the item's job at the listed revision ended
  `superseded` (the store's transcript was written first), and, for a meeting, when its
  copy holds the store's own transcript: no job replaces a store transcript.
- **Skips it** when a title or participant rule keeps a meeting out. The turn judges it on
  its topic, and on its participants (one read) only when a participant rule needs them,
  before any job, as it judges a meeting it writes before downloading the transcript.
- **Queues a job** otherwise: an ingestion job in `home(src)[0]`, the namespace or the
  source's mirror, at the address `media:<source id>:<digest of the item's address>`, with
  no file name or title, actor the sync worker, class `imported`, and the item's kind,
  address, revision and file id in its media record (`media.source`), with, for a meeting
  a scope by user listed, the key of that user, which its copy names as a transcript's
  does. A new item takes room under the turn's document bound, so one turn cannot queue
  a whole folder past it.

The job, on any replica, opens the item again: a recording's details and a fresh download
address (the listing's may have expired), or the Drive file's metadata, each request in a
draw scope of the source's upstream budget. It streams the bytes from the store's own HTTPS
hosts (`_vendor.stream_capped`: every redirect checked against those hosts, the bearer
sent only to the first origin, cut at the media bound) to the transcriber, and stores none
of them. A job whose source no longer transcribes its media (`transcribe` turned off, its
kind removed from a Drive `include`) ends before any read. A job whose source is paused,
or held by its environment tier, waits `source_busy` before either step reads anything:
both read the source's row again (`media_sources._source_of`), so neither the media read
nor the write calls the store or writes a copy. The write runs under the source's turn
lease and its governance gate, opened before anything else is read: it
reads the item's head in `home(src)` and leaves a store transcript in place
(`superseded`); for a new copy it asks the org's room; only then does it read the stored
transcript and the item's title, time and access from the store, and write the
transcript through `discussion_writes.write_item` at the item's address. A recording's
machine copy has the revision `stt:<start>`: an incremental listing counts it unchanged
unless the listing shows a transcript file, and a full listing describes it again, so a
store transcript made since replaces it there. A Drive copy keeps the file's revision. A
store that answers 429 or a turn that holds the lease puts the job back to wait
(`rate_limited`, `source_busy`) without spending an attempt, and so does a governance
gate that cannot decide yet (a control, rule, exclusion, suppression, hold or opt-out
read that failed, or the org at its documents limit), a credential checkout that does
not answer in time, or a connected source's checkout while mirror readiness is not green
([mirror readiness](#mirror-readiness)). A `source_busy` wait starts at a minute and
doubles while the source stays busy, to an hour. A write the gate refuses fails the job
`write_refused`. A required regression suite that holds the copy's text is no wait, since
it holds until an administrator records results: it fails the job `checks_required`,
which the next listing that names the item records held (above). An item gone or changed
at the store cancels it (`source_changed`); a refused credential fails it
(`credential_invalid`).

**Mirrored sources.** A mirrored source's job is a mirror row, run inside the private
scope: its quota and ledger rows are the mirror's, it takes no share of the namespace's
cost cap, and no log, metric, span or pass figure carries it. Its namespace row shows only
`transcription_codes`, the codes its last turn saw, without counts.

**What a pass costs.** A turn adds one count of the source's open media items, and one
read of its jobs when it lists a media item, with one more for each further page of job
addresses its items fall in. Each job adds the item's detail read, the download and, at
write time, one more detail read, all charged to the source's upstream budget. A
recording's machine copy costs its detail reads (at most two store requests) and one of
the pass bound once a full listing, and nothing on an incremental one; no summary is read
beside it.

## A source a worker syncs for an agent

An agent that runs beside an account host has no person to own a source and no
credential Loom may hold: the host's tool channel adds the credential to each call. So a
namespace administrator assigns the source instead, with
`knowledge.source.worker_assign`: the row names the worker subject whose own token syncs
the source (`worker_subject`: an agent's subject `sa:<trust>:<agent>`, or a service
account's that is no agent's, for
[a shared namespace](#where-an-assigned-source-lives)), the reader that
subject runs (`reader`), the host's id of the connection (`ref`) with its `generation`,
the digest of the reader profile the administrator approved (`profile_digest`), and the
documents: 1 to 1,000 ids (`selection: selected`) or one container the worker lists on
each pass (`selection: listed`). The registration's own fields (`reader`, `ref`,
`profile_digest`, `selection`) each have a closed alphabet, so none holds an address, a
tool name or a credential. An item id is the host's opaque id: free text, stored as sent
and shown to every reader of the namespace by `list` and `inspect`, so a host never puts
a secret in one. The assignment writes no document and starts no sync.

The row is a worker row (`kind` `mcp`, `credential_mode` `worker`) with no owner and no
credential; its registration is stored under the config key `worker_assignment`, beside
the sealed registration's `worker_registration`
([source registration](mcp-source-worker-boundary.md#source-registration)), and only
`insert_assigned_source` writes it active. Its `access` says who reads the copies:

- `namespace`, the default: the copies live in the namespace itself, so every reader of
  the namespace reads them. `access_rule` answers `collection_wide`, `stores_copy` true,
  and `later_matches` true only for a `listed` source.
- `mirrored`: each upload carries the access list the worker read upstream, and the copy
  lives in the namespace's mirror, read only by the readers its list admits while the
  list is younger than the source's `permission_lag_bound_s`
  ([access lists on worker uploads](access-lists.md)). `access_rule` answers
  `source_permission_checked`, with the limit `groups_not_expanded` unless the source's
  [identity stream](access-lists.md#identity-stream) is on, or `unavailable` (`auth_off`)
  on a deployment without sign-in, where no reader can be told apart.

A call that leaves `access` out assigns a new source as `namespace`, and keeps a held
source's access and bound, so a pause or an item change never switches either. One that
sends the other access switches the held source: its copies at the previous home are
retired and its next full turn sends every document to the new one, and a switch to
`namespace` needs the `preview_sha256` of its preview
([switching who reads a source](access-lists.md#switching-who-reads-a-source)). Because
the audience is fixed where the source is assigned, the assignment checks it there:

| Case                                                                           | Answer                                                                         |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------ |
| The caller is not the namespace's administrator                                | 403, the op's role refusal                                                     |
| The caller is the worker subject                                               | 403 `SOURCE_WORKER_SELF_ASSIGNED`                                              |
| An agent's `worker_subject`, and the namespace is not that agent's own         | 422 `SOURCE_WORKER_NAMESPACE`                                                  |
| Any other `worker_subject`, and the namespace is an agent's own                | 422 `SOURCE_WORKER_NAMESPACE`                                                  |
| Any other `worker_subject`, and the namespace takes no shared source           | 422 `PERSONAL_NAMESPACE` or `NAMESPACE_INACTIVE`, as for `add`                 |
| No `worker_subject`                                                            | 422 `SOURCE_WORKER_NAMESPACE`                                                  |
| The agent has lent the namespace to another agent (`grants.share_agent`)       | 409 `SOURCE_WORKER_NAMESPACE_SHARED`                                           |
| A live process reports a schema below the migration that adds `worker_subject` | 503 `OVERLOADED`, `reason: rollout_incomplete`, retry after 30 s               |
| `access: mirrored` while a live process does not store access lists            | 503 `OVERLOADED`, `reason: rollout_incomplete`, retry after 30 s               |
| `access: mirrored` with `changed_since`                                        | 422 `BAD_CONFIG`: a mirrored source lists every document each turn             |
| `permission_lag_bound_s` without `access: mirrored`, or below its floor        | 422 `BAD_CONFIG` naming the field and the limit                                |
| `permission_lag_bound_s` above the deployment's cap                            | 422 `BAD_CONFIG`, `reason: bound_above_cap`, with `setting` and `limit`        |
| An `access` other than the held source's, while a live process cannot switch   | 503 `OVERLOADED`, `reason: rollout_incomplete`, retry after 30 s               |
| An `access` other than the held source's, while its last switch is retiring    | 409 `SOURCE_RETIRING`                                                          |
| `access: namespace` on a mirrored source without its preview's hash            | 409 `PRECONDITION_FAILED`, `reason: preview_required`                          |
| `access: namespace` on a mirrored source with a hash that no longer matches    | 409 `PRECONDITION_FAILED`, `reason: preview_changed`                           |
| No source of that name                                                         | the name and quota checks of `add`, then one row; `created: true`              |
| A source of that name that is not an assignment                                | 422 `SOURCE_EXISTS`                                                            |
| A removed worker source of that name that was not an assignment                | 422 `SOURCE_WORKER_OWNED`: that removed source keeps its name                  |
| A removed assignment of that name whose retirement entry is pending            | 409 `SOURCE_RETIRING`: retry once it is cleared, or use another name           |
| A removed assignment of that name whose retirement entry is cleared            | as for no source of that name: one row with a new `source_id`; `created: true` |
| An assignment another subject made                                             | 403 `SOURCE_MANAGED_BY_REGISTRANT`                                             |
| The same assignment again, clearing nothing                                    | no row; `changed: false`                                                       |
| The same assignment again, clearing an unneeded acknowledgement or due stamp   | one version row without it; `changed: true` (below the table)                  |
| Another `generation`, `profile_digest`, `selection`, items, bound or pause     | one version row, same `source_id`; `changed: true`; the copies stay            |
| Another `worker_subject`, `reader` or `ref`                                    | 409 `SOURCE_REPLACED`: remove the source, then assign the new one              |

An assigned source counts against the namespace's source quota
(`LOOM_KNOWLEDGE_SOURCES_MAX_PER_NAMESPACE`), not a person's.

The same assignment sent again clears what a source no longer needs once it needs neither
an acknowledgement nor a declaration: the acknowledgement it holds on any call, and its
due stamp only on a person's call over HTTP, so the same assignment from a bot, a service
account or an agent over MCP leaves a withheld source withheld
([a collection-wide copy of per-item content](#a-collection-wide-copy-of-per-item-content)).

`knowledge.source.worker_assign_preview` (experimental;
`loom knowledge source assign --dry-run`) takes the assignment's input, makes every
check of the table through the same code and answers the refusal the assignment would.
Otherwise it answers what the assignment would do and who would read the result:
`created` and `changed`, the `source_id` of a source that exists, the `access_rule` the
stored source would then show, `stores_copy`, `includes_later_matches` (true only for a
`listed` source) and `item_count`, and for a mirrored source the deployment's limits on
its bound: `permission_lag_bound_min_s`, `permission_lag_bound_max_s` and
`permission_lag_bound_default_s` (0 for a namespace source). Its `changed` counts what
the same caller's assignment clears, so a person's preview over HTTP of an assignment
sent again answers `changed: true` where that assignment clears a due stamp, and the
dashboard's **Edit assignment** saves it. The preview writes no row, no sync
state, no audit entry and no idempotency record. It takes no lease either, so it
describes the moment it read: the assignment makes every check again under the lease,
and a source another call changed in between is answered by the assignment, not by the
preview. A build that does
not know the operation answers 404 and writes nothing.

### Where an assigned source lives

The worker subject's kind decides the namespace, and the subject's form decides the
kind: `sa:<trust>:<agent>` is an agent's subject, and any other subject is not.

| Worker subject                                             | Namespace                | Who reads the copies                                            | What its claim reads                 |
| ---------------------------------------------------------- | ------------------------ | --------------------------------------------------------------- | ------------------------------------ |
| An agent's                                                 | That agent's own, only   | The agent, and whoever an administrator granted the namespace   | The agent's own namespace            |
| Any other: a service account that runs a worker for a team | A shared namespace, only | Every reader of the namespace, as for a source `add` registered | The org's rows that name the subject |

With `access: mirrored` the copies of either live in the namespace's mirror instead, and
each is read by the readers its own list admits, a subset of the namespace's readers.

**An agent's own namespace** is the directory row the agent's trust made: active, tagged
for the trust and owned by the agent. A share is a live grant the agent made to another
subject: the admin grant the agent's namespace starts with is none, and a grant an
administrator made on the namespace is that administrator's decision and refuses
nothing. The other way round, `grants.share_agent` answers 409
`NAMESPACE_HOLDS_ASSIGNED_SOURCE` while the namespace holds an active assignment, and
both run under the namespace's source lease, so neither lands beside the other.

**A shared namespace** is one no workload trust made for an agent, which takes a shared
source. Its directory row carries no trust's tag, the mark a trust sets on each agent's
namespace and no caller can set; a released agent's namespace keeps the tag and is
refused too. It passes the checks of `knowledge.source.add`: never a person's own place,
never an inactive namespace. A namespace with no directory row is shared. The share rule
does not apply: the namespace's readers are the audience, whoever granted them. So a
source whose upstream not every reader of the namespace may read is not assigned to a
shared namespace as `namespace`: it is assigned as `mirrored`, or stays a source a person
owns.

The assignment does not prove what a subject string names. Only a service account
calling as itself is answered a turn ([who is answered](#a-worker-subjects-turn)), so a
source that names a person is stored, shown, and never synced. A source assigned in a
shared namespace to a service account whose token does not hold the writer role there is
stored and shown as well, and no turn of it starts: its row keeps the `sync.status` and
`sync.last_synced_at` of its last turn, both empty when it ran none, and a copy it holds
is served until the [copy age bound](#copies-of-a-connection-nobody-verified) passes. No
row names a subject that is no agent's in an agent's namespace: the assignment refuses
it, and a trust never makes an agent's namespace over a name that holds an active source,
which counts as a namespace in use.

Only the subject that assigned a source changes it, an org administrator included. That
subject sends the assignment again from the API, with `loom knowledge source assign`, or
with **Edit assignment** on the dashboard's Sources list, which edits the items and
`max_documents` and saves only an assignment the preview answered.
`knowledge.source.list` and `inspect` show it to every reader of the namespace, since it
holds no private detail: its `kind`, `credential_mode`, `access`, `items`,
`worker_subject`, `reader`, `max_documents`, `managed_by` (the subject that assigned it)
and its `sync`. A copy carries its upload's label, so a reader whose labels may hide a
document of the namespace, or could not be read, is shown none of the turn's counts, held
puts, `profile_changed`, `copies_expired_at` or `last_full_at` in `sync`, as for a mirrored
assignment, and its entry says `counts_withheld`
([labels](labels.md#reading-labelled-rows)). `add`, `update`,
`check`, `rotate`, the push ops and the sealed registration's ops refuse it as they
refuse any worker source. An assignment names no owner, so no owner's deletion can have
removed it: no restore check counts it, and a restore leaves it as the backup held it.

### A worker subject's turn

The worker subject syncs each of its sources one turn at a time, and may run turns of
several sources at once. `knowledge.source.worker.claim` (experimental) answers the next
due source assigned to the caller, and
`knowledge.source.worker.commit` (experimental) records how far the turn got and how it
ended. Inside a turn `knowledge.source.worker.put` (experimental) uploads one document,
`knowledge.source.worker.stored` (experimental) lists what Loom holds of the source and
`knowledge.source.worker.renew` (experimental) renews the turn's upstream share. Loom
runs no reader and holds no credential: the worker lists and fetches. A source assigned
with `identity_stream` also has identity turns, claimed before a due document turn by a
claim that lists `identities` in `kinds` and paces its reads: the worker reads the
source's users and groups and sends them with
`knowledge.source.worker.put_identities` (experimental), and its last page ends the turn
in place of a commit ([identity stream](access-lists.md#identity-stream)).

**Who is answered.** A claim is answered by assignment, and across the org only where
the caller's token holds the writer role on the source's namespace; a commit needs the
writer role on the source's namespace and then the assignment. The
caller is a worker subject when its verified token is a service account's own token,
carries no impersonation and no read narrowing, and belongs to the body's `org`. An
agent's claim reads only the agent's own namespace, with one bounded statement over the
registry on the sorting key prefix `(org, namespace)` and one over the sync states of
that namespace, and keeps the active rows whose `worker_subject` is the caller: a row
that names the agent in another namespace is never offered. A subject that is no
agent's has no namespace of its own, so its claim reads the org: one statement over the
registry on the sorting key prefix `org` that answers only the active rows whose
`worker_subject` is the caller, by namespace and name, 2,000 at most and without their
items, and one statement over the sync states of those rows. Neither is repeated per
namespace. Before a turn starts, that claim reads the due source's whole row and offers
it only at the version the first read answered and while it still names the caller. It
starts no turn its caller could not commit: a due source in a namespace where the
caller's token does not hold the writer role is passed over before its row is read, with
no lease taken, and the claim goes on to the caller's next due source. The gate that
admits a commit decides the role, from the caller's grants read once a claim and not
once a source, and grants that cannot be read refuse the claim with 503. An agent's
claim is not checked so: it reads the agent's own namespace, where the agent holds its
role. An agent whose grant on its own namespace an administrator revoked or lowered to
viewer is still offered its sources, and the transport refuses its commits. A
worker subject is offered at most 2,000 sources: a team with more runs another worker
under another subject. A caller that is no
worker subject, or one with no source, is answered `status: none` exactly as a worker
with nothing due, so the answer never says whether a source exists. A commit names its
namespace, so the transport first requires the writer role there and refuses a caller
without it as it refuses any namespace the caller cannot write; past that gate every
failure is one answer, 409 `CLAIM_LOST`: a missing source, another subject's source, a
claim that is not current. A namespace writer who is not the worker subject cannot
commit, and nobody claims a source assigned to another subject. `stored`, `put`,
`put_batch`, `put_identities` and `renew` are answered as a commit is: the writer role on
the namespace they name, then the assignment and a current claim, and 409 `CLAIM_LOST`
for anything else, with nothing written. A token with a narrowed read scope is refused
all seven ops.

**One turn per source.** A turn is the lease every source's sync turn takes
(`knowledge-source-sync:` and the source's key, in the Keeper-backed lease table),
held for `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS` and never renewed. The claim is
`w1.<row version>.<32 random bytes>`, a bearer secret of that one turn: the lease's
holder is a digest of it, and Loom stores the claim nowhere. A claim is answered only
after the lease is taken, so two concurrent claims give one turn. Under the lease the
claim reads the source's sync state once more and answers from that read: when another
replica of the worker ended the source's turn meanwhile and the source is no longer due,
the claim gives the lease back and tries the next source. Each commit reads the
registry row fresh: any rewrite of the row since the claim (an item change, a pause, a
removal, a rewrite by an older build) changes its version, which ends the turn and
releases its lease. A commit also needs the lease row to name the claim's holder and not
to have lapsed. After a turn's last commit only that commit's retry is answered:
`stored` and `put` with the claim answer `CLAIM_LOST`, whether or not the lease row is
still there. A source whose removal is queued is not claimed. The audit log records
each commit with the source, the worker subject, the counts and the outcome, never the
claim or the checkpoint; a claim writes no audit row, no trace input and no idempotency
record.

**What a turn carries.** The claim answers the source's reader, connection id,
generation, profile digest, selection, items, whether to list everything (`full`), the
`checkpoint` the last turn on this row version left, `remaining_documents` (the source's
`max_documents` less its live copies, each part of an email thread one) and `excluded`:
the upstream ids of the documents on the source's
[exclusion list](#a-sources-exclusion-list), at most 1,000, which the turn skips, and
the source's `access` with, for a mirrored source, its
`permission_lag_bound_s`. The claim also carries `page_size_floor` and `page_retries`,
the `knowledge_page_size_floor` and `knowledge_page_retries` settings at the claim,
which a mapped listing steps a failing page down with
([page size](source-mapping.md#page-size)). It also answers `proven`, the capability
words the stored [qualification](source-contract.md#qualification) proved for the spec
the turn binds, its `profile_digest`, empty for none, and `cursor_hold_left`, the turns
that may still keep the checkpoint on a page whose document failed with
`upstream_unavailable` or `timeout`: 3, less the turns that kept it since a commit last
moved it. Each commit carries a `seq` that rises by one, an opaque `checkpoint` of at
most 4,096 bytes, the turn's counts so far and, once a document failed,
`failed_reasons`: the failed documents by reason, each one of a closed set, at most 16,
with any other reason refused 422. A commit whose `seq` the state already holds answers
`ok` and writes nothing, so a retried commit is safe, the last one included. The last
commit says `done` with `listing: complete` or `partial`, `held` when the turn kept its
checkpoint for such a document ([a held cursor](source-mapping.md#the-engines-turn)),
which has the next turn start a minute later, and, when the turn failed, one error code.

**What a turn uploads.** `put` carries one document: its `document_id`
and `revision` on the host, a `title`, a `source_link`, a `mime_type`
(`text/plain`, `text/markdown`, an issue thread's record,
`application/vnd.loom.issue-thread+json`, which Loom composes as a native
tracker's issue, or an email thread's record,
`application/vnd.loom.email-thread+json`, which Loom composes as a mail source's
thread: [shapes](../guides/document-worker-as-a-service.md#shapes)),
an optional `modified_at` (when the host last changed the document, ISO 8601
with an offset), an optional `created_at` (when the host created it, in the
same form) and `source_author` (who created it, a display name of at most 512
characters), optional `tags` (at most 32, each 1 to 64 characters), the text as
`payload` and the text's `text_sha256`. A payload is the text itself or, with
`payload_encoding: gzip`, the base64 of one gzip stream, at most 8,000,000 characters;
a longer payload is refused as invalid input. Loom inflates at most one byte past the
4,000,000 byte bound and answers `status: too_large` for a text over it. A stream that
is cut short or followed by more data, a text that is not UTF-8, a hash that is not
the text's, a `modified_at` or `created_at` that is not such a time, a link that is not
an `https` address, and a tag that starts with `source:`, `source-id:` or
`source-kind:` in any case are refused with 422, and no refusal repeats the payload or
a tag. The title loses its control characters and is cut at 512 characters. A
`modified_at` before 1970 or from 2100 on is not stored, and the document is; neither is
a `created_at` out of that range or at the epoch instant, which an upstream sends for an
unknown time, nor a `source_author` that holds an email address. A worker sends the two
only to a server that lists `put_dates` in `server_features`.

The copy is written at `source-doc:<source id>:<sha256 of the document id>` by one
upsert on the knowledge write path, as `source_class` `imported`, with the tags
`source-kind:design_doc`, `source:<name>` and `source-id:<source id>` and after them
the upload's `tags`, and with the host's id, revision and link in its metadata,
`modified_at` in UTC as `source_modified_at`, `created_at` in UTC as `source_created_at`
and the author, on one line and cut at 256 characters, as `source_author`. The upload's
tags are plain document tags: `knowledge.list` and `knowledge.search` filter by them as
by any tag. A copy keeps the tags of the upload that wrote it, so an upload answered
`unchanged` changes none. The answer's `status` says what happened:

| `status`          | Meaning                                                                                                                                                                                                                                          |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `stored`          | The copy is written; `source_uri` is its address.                                                                                                                                                                                                |
| `unchanged`       | A searchable copy of this title and text is already there, or the document is on the source's [exclusion list](#a-sources-exclusion-list). No chunk is written and nothing is embedded; a copy at another revision has its document row written. |
| `too_large`       | The text is over the bound; nothing is written.                                                                                                                                                                                                  |
| `over_cap`        | The document is new and the source holds `max_documents` live copies, each part of an email thread one; nothing is written. A thread refused at a new part keeps the parts before it.                                                            |
| `over_budget`     | The model gateway refused the embedding call for the namespace's identity; nothing is written.                                                                                                                                                   |
| `access_missing`  | A mirrored source's upload carries no access list, or one the server does not store (`reason`); nothing is written.                                                                                                                              |
| `invalid_format`  | The issue or email thread's record breaks its format; `reason` is the dotted path of the first key it refused. Nothing is written.                                                                                                               |
| `mailbox_refused` | The email thread's mailbox is one the source does not name, or one the personal-mailbox guard holds pending or refuses; `reason` is the rule. Nothing is written.                                                                                |

Loom decides `unchanged` from the stored row: the hash the row builder would write for
the upload's title and text, and a copy that has live chunks. The hash is of the title
and the text joined by a line break, and it folds spacing, line breaks and compatibility
characters (a ligature, a full-width letter). A copy whose chunks never landed, or whose
hash is another, is written again whole. A copy at the upload's revision is left as it
is, whatever the upload's tags, and keeps the text it holds. A copy at another revision
is compared by its title, text and tags as stored. With the upload's text and the title
it would store, character for character, and the upload's tags, in the upload's order,
`put` writes one row of `loom.documents` over the version it read and nothing else: the
row carries the copy's text, tags, author and document revision and takes the upload's
`revision`, link and other metadata, and it keeps the `source_modified_at` the copy
holds, or none, because the text did not change. No embedding call is made, no chunk row
is written and no chunk version is retired, so the chunks, which hold the same text and
tags, stay live under the new row, and the next `stored` lists the copy as searchable at
the upload's revision. With a title or a text that differs in what the hash folds, or
with other tags, the copy is written again whole, so it holds the text as uploaded and
the title as `put` stores it, and the chunks a tag filter reads carry the tags of the
row. So is a copy whose row does not store `imported`: a row written alone keeps the
class it holds, and the whole write stores `imported` on the row and on each chunk. A
listing that changes every revision and no text, such as a site deploy, therefore costs
one document row a document.

The cap is one count of the source's live copies before the write,
with no lock between the two: puts of new documents in flight together can each count
below `max_documents` and all be stored, so a source can pass its cap by the number of
puts in flight. `over_budget` is any refusal of the gateway for that identity, over its
budget or not allowed. An embedding call not sent for its endpoint
([model endpoint posture](security.md#model-endpoint-posture)) is no count: `put` answers
503 `MODEL_ENDPOINT_INSECURE` and writes nothing, which ends the worker's turn with
`internal`. A live document at the address that carries another actor is
never replaced: `put` answers 409 `SOURCE_ADDRESS_TAKEN`. The write proves the turn three
times: when the request arrives, before the embedding call, and again immediately before
the storage writes, where it reads the lease's holder and the registry row's version. A
write of the document row alone proves it twice: when the request arrives and
immediately before the row is written. A
turn that ended meanwhile answers `CLAIM_LOST` and writes nothing. A proof that finds
the row gone or rewritten releases the turn's lease, so a removal or an erasure of the
namespace does not wait for it to lapse. A `put` already past its last proof when the
source is removed is retired by the queue, which waits out a turn's bound
([removing an assigned source](#removing-an-assigned-source)).

**A batch of uploads.** `knowledge.source.worker.put_batch` (experimental) carries 1 to
500 documents of a turn, each with a put's fields, and every claim lists `put_batch` in
`server_features`. While an upgrade rolls, a replica of the build before answers the op
404 as one it does not serve, and a worker uploads those documents with `put`, which
both builds serve. A text type carries its text as a `put` does. A document type the
deployment's extractor converts, such as `application/pdf`, carries base64 of the file's
bytes with `payload_encoding: base64` and the bytes' SHA-256 as `text_sha256`, at most
four of them a call. Its payload has a `put`'s bound of 8,000,000 characters, so a file
holds at most 6,000,000 bytes, and a longer payload refuses the call with 422. When the
file bound a source's sync reads (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES`) is lower,
a file past it answers `too_large`. Its copy stores the extractor's Markdown and the
bytes' hash as `source_bytes_sha256`, and an entry whose copy holds the same bytes,
revision, title and list answers `unchanged` without an extraction, so a batch sent
again costs the extractor nothing. An issue or email thread's record
([shapes](../guides/document-worker-as-a-service.md#shapes)), at most 20 threads a call,
is written alone, in its place, after the entries before it, as its `put` writes it: the
bulk write stores no turn map. A document id appears once a call, and the call is
refused with 422 otherwise.

Each entry answers one of `put`'s statuses, `stored`, `unchanged`, `too_large`,
`over_cap`, `over_budget`, `access_missing` or, for an issue or email thread,
`invalid_format`, for an email thread `mailbox_refused`, and for a document type `no_extractor` (no extractor of the deployment converts it, or
the one it goes to refuses the server's credential) or `extraction_failed` (the
extractor's code is the `reason`). It is decided as a `put` of it alone would be, with
one difference: a batch never rewrites a copy's row alone, but for an issue or email
thread, which it writes as its `put` does. A new revision of a copy's text, or a list
due a refresh at the same revision, is written whole and answers `stored`, where `put`
rewrites the row and answers `unchanged`; its vectors are reused from the copy's chunks,
so it costs no embedding call. The entries are taken in order and the call stops at the
first that fails: that entry answers `failed` with the `error_code`, `reason` and
`retry_after_s` a `put` of it would have been refused with
(`SOURCE_ADDRESS_TAKEN`, `CHECKS_REQUIRED`, `VALIDATION_FAILED` with the reason
`secret_refused`, and so on), and every later entry answers `not_attempted` and is not
written. In a turn whose claim listed `batch_past_refusals` among its `features`, the
call goes on past an entry refused for its own document with no wait
(`VALIDATION_FAILED`, `SOURCE_ADDRESS_TAKEN` or `CHECKS_REQUIRED`) by its plan, the
screen, its address, its label or a thread's own write: that entry answers its `failed`
code, nothing of it is written, it takes none of the source's room, and every other
entry is decided and written as in a call without it. A refusal of the bulk write's own
checks, such as one a required suite holds, still ends the call. The claim records the
word for its own turn in the sync state, and the source's next claim drops the record,
so a turn whose worker does not list the word gets the answer that stops. The failed
entry's `category` and `retryable` are the class the HTTP body of a
`put_batch` call refused with that error carries
([the error envelope](../reference/errors.md#the-error-envelope-over-http)), except that
a dependency that cannot answer now is `dependency` and retryable whatever its code, and
that `BATCH_SPLIT`, the worker's cue to send smaller batches, has no class. An entry is
written whole or not at all, but for an email thread, whose parts are written in turn:
an entry that stops at a part answers that part's status and keeps the parts before it,
one the call's unfurl deadline defers at a later part answers `not_attempted` and keeps
the parts already written, and `stored` lists such a thread not current, so the worker
sends it again. On a mirrored source whose namespace has no mirror yet, the first entry
whose list the call accepts makes the mirror, as a `put` of it would; a batch with no
such entry, or one that ends before it, makes none.

The call decides the whole batch before it writes, up to its first thread: one keyed
read of the copies at the entries' addresses, the exclusion list and the card's tags
once, each entry's access list, a text's payload before its fields and a document type's
bytes after them, a document type extracted once no other writer holds its address and
the source's cap admits its copy, or may once the keep-out read retires a copy of the
batch (a `put` of the original checks both before its extraction), one read of the
person erasures' keep-out entries, one screen of every text, and then, entry by entry,
the address another writer holds, the source's cap (each new copy of the call that its
label admits counted, the turn's access probe never, as for `put`), the `unchanged` rule
and the entry's label. Each run of entries after a thread takes its own keep-out read
and screen. A copy a person erasure's keep-out holds is retired when the keep-out
entries are read, as a `put` retires it before its screen, and stays retired when an
earlier entry then ends the batch: its entry answers `not_attempted`, and `unchanged`
when the worker sends it again. The call holds its texts until its write, and inflating
a text costs it the same whether or not it is written, so the texts of its entries,
inflated or extracted, an entry's answered without a write (such as `unchanged` or
`too_large`) included, hold at most 32,000,000 bytes: the entry past that answers
`failed` with `BATCH_SPLIT`, and the worker sends it and the rest in smaller batches.
The entries left are written on the bulk write path: one embedding pass, one chunks
insert and one documents commit under the turn's proof, as `put` writes its copy. A
failure of that write as a whole (the turn ended, a store, the provider) writes none of
them and ends the batch at its first. When the provider refuses a window of several
entries as too long without naming it, the first answers `failed` with `BATCH_SPLIT`,
and the worker sends them again in smaller batches. When the model gateway refuses the
embedding call, nothing is written and each entry to write answers `over_budget`, as its
`put` would, up to an entry the write's own checks refused, such as one a required suite
holds, which answers its own `failed` code and ends the batch. An embedding call not
sent for its endpoint writes nothing and ends the batch at its first entry to write,
which answers `failed` with `MODEL_ENDPOINT_INSECURE`. A dependency that cannot answer
now, the extractor, the embedding provider or a store, answers its code, such as
`EXTRACTOR_UNAVAILABLE` or `PROVIDER_UNAVAILABLE`, with the wait it asked for in
`retry_after_s`, or 30 seconds. A claim that does not hold before any entry is answered
refuses the call (409 `CLAIM_LOST`); after that it is the `failed` code of the entry it
stopped at. The worker sends each call with an [idempotency
key](../reference/http-api.md#idempotency) that names one batch of one turn, so a batch
sent again answers what the first answered and writes nothing. One audit row records
each bulk write of the call: the source, the number of copies stored, the writer rule,
and by the hash of its address the label of each of the first 200 copies whose label is
not computed from the writer's reads alone. An issue thread's copy is labelled, counted
and audited under `put_batch` too, in a row of its own that holds what its `put`'s row
would: the source, its address by its hash and its label.

**How the worker batches.** The sync engine of the source worker, run as the
`loom-source-sync` service and beside an account host (`host.run_once`), queues a turn's
uploads while the claim answer lists `put_batch` and sends them before each commit, so a
checkpoint never passes an upload that was not answered: up to `batch_entries` uploads
(500), 20 threads and 16 MiB a call, half the default request cap, or the host channel's
cap, and a document id that is already queued sends the queue first. The queue is also
sent with the turn's first upload to an id with no copy and with its first past the
claim's `remaining_documents`, so `over_budget` at the claim and `over_cap` stop the
fetches of such documents as early as when each went by `put`; an embedding refusal that
starts partway through a turn can still cost up to a batch of fetches more. When the
queued uploads reach the turn's upload bound, the queue is sent and the bound read
again, so a mirrored refresh spends none of it, as by `put`. A turn that sends batches
stops listing and fetching sooner than a turn of puts, by the 180 s a batch may take or
by half its reading time when that is less, the time the batch its deadline cuts has to
answer before the last commit's 30 s: a claim of 390 s or more keeps the whole 180 s, so
an answer at its first try lands before them, and a shorter one half its reading time,
which a slower answer can outlast. The absence check after a completed listing reads
until those 30 s. A reader failure that ends the turn sends the queue too, except
`reconnect_required` and `access_revoked`, whose last commit retires every copy of the
source. A call's key is the first 32 hex digits of the claim's SHA-256 and the call's
number in the turn, so a key names no claim. The service waits 180 s for a batch's
answer, the op's own bound. A call whose connection failed goes again once under its
key, and one answered `IDEMPOTENT_IN_PROGRESS` while its first copy still runs asks
again at doubling waits for 180 s in all. A call refused whole with 413 or 422, or an
entry answered `BATCH_SPLIT`, is sent again in halves until the entry at fault goes
alone and is counted as its `put` would be. An entry answered `failed` with a code that
names its own document is counted `failed`, as its `put` would be. Every claim lists
`batch_past_refusals`, so a server that reads the word answers the rest of the call past
such an entry, and one send of the queue costs one call however many it refuses before
the bulk write's checks. A call that ends there (at an earlier build, or at the bulk
write's checks) has the rest sent in the next call, whole after the first such stop in
one send of the queue. After a later one the next call takes half of what its call left,
and each call answered whole lets the next take twice as many: Loom decides every entry
of a call before it answers the first that fails, so a run of n such entries, as when a
label the source's copy cannot carry refuses each, costs it a few times n decisions in
up to about 2n calls, and not n(n+1)/2 decisions in n calls. One with `retry_after_s` is
waited for once, and a second such wait, or one that would end after the turn stops
reading, ends the turn as a rate limit does. No call of a send but its first starts
after the turn stops reading, and no call at all once a call of the turn answered after
that: the time kept for one call is spent. The page is not committed, and the next turn
reads what was not sent. A 404 for the op sends the queue, and the rest of the turn, by
`put`, none past the turn's deadline. A batch of up to 500 uploads spends one token of
the `source.worker.write` bucket, as one `put` does.

**Throughput.** The default `source.worker.write` bucket admits a namespace 0.5 calls a
second after a burst of 40, 1,800 calls an hour. 100,000 documents in `put_batch` calls
of 500 entries take 200 calls and a commit a turn, which fit in that hour, where 100,000
puts would not. The `worker-backfill` leg of `bench/documents_scale.py` measures whether
one source on one process stores them in under an hour against a server on the local
embedder ([worker backfill](../benchmarks/results.md#worker-backfill)).

**What Loom holds.** `stored` answers a page of the source's own key range in address
order: each copy's `document_id`, `revision`, `content_sha256` and whether it is
`searchable`, never its text, title or link. A page holds at most 500 items and
1,000,000 bytes; `next` is the cursor of the following page, empty at the end. A page
reads its addresses first and then the chunks of that address range alone.

With `document_ids`, at most 500 host ids, `stored` answers the source's copies of those
documents and no other. Each id is one address, built from the turn's own source id,
so an id names a copy of this source or nothing. One statement reads the documents and
their chunks with `source_uri IN` the addresses inside `(org, namespace)`. In
`loom.documents` each address is a point of the sort key, so the documents read follow
the ids a call names. `loom.chunks` sorts by embedding model before address, in
granules of up to 8,192 rows, so each address selects the whole granules its chunks lie
in: the chunks read are those granules, which is the source's whole chunk range once the
addresses of a call reach every granule of it. The answer keeps the page bounds, and a
`next` continues it among the same ids.

The worker asks for the ids of each listing page before it decides what to upload and
what to report removed, so a turn's `stored` calls follow what it lists: one for every
500 ids of a page it reads. A turn uploads up to `documents_per_turn` documents, 500 for
the service and 40 beside an account host, and the page its bound cuts is listed again
by the next turn, so a first import of N documents, in pages of up to 500 ids, makes
about N / min(page size, `documents_per_turn`) `stored` calls, and N /
`documents_per_turn` more when the bound is a whole number of pages: the bound is
checked at a document to upload, so a turn whose last upload ends a page lists the next
page and asks for its copies before it stops, and the next turn asks again. At the
service's defaults, 500 uploads a turn and pages of 500, that is about 2N / 500 calls.
It pages every copy once, in the turn that ends a full listing of a `listed` source, to
find the copies the listing no longer names. That read stops 30 seconds before the
claim ends: the turn then ends `partial` and reports no copy absent, so its last commit
lands inside the claim. An answer that holds a copy the call did not name came from a
build that does not read `document_ids`: the worker then pages every copy once and keeps
the list for the rest of the turn.

**What a reader is told of the range.** `knowledge.source.list` and `inspect` answer the
start of the source's addresses, `source-doc:<source id>:`, as its `uri_prefix`, to
every reader of the namespace: the copies are that namespace's own documents, whose
addresses a reader already sees. The handler computes it with `assigned_prefix` from the
registry row it read, and `put` builds a copy's address as that prefix and the hash
(`assigned_uri`), so the range a caller passes as `uri_prefix` to `knowledge.search`,
and the address it derives from a document id it stored, are the ones the worker
writes. Nothing is stored and no statement is added. A row that is not an assignment
answers `""`: a native source's documents keep the addresses their store gives them,
and a sealed registration's copies live in the mirror.

**A mirrored source's turn.** Each `put` carries the document's `access`, the list the
worker read upstream with the time it read it, and the copy is written in the
namespace's mirror at the address above followed by `#<source id>`. `stored` reads the
mirror and answers each copy's `access_checked_at`; a mirrored source has no
`changed_since`, so every turn lists every document and each list is read again within
the source's bound. An upload without a list, or with one the server cannot store,
answers `status: access_missing` with its `reason` and writes nothing, and a namespace
source's upload that carries a list is refused with 422. The claim answers
`access_lists` among its `server_features` once every live process stores lists, and
offers no mirrored source before then
([access lists on worker uploads](access-lists.md)).

**What a turn reports as removed.** A commit's `observations` name documents the host
no longer serves to the worker's account, each with a `kind`: `gone` (the host says it
was deleted), `denied` (the account can no longer read it) or `absent` (a listing did
not contain it). `absent` is evidence only of a whole listing, so it is accepted only
when the turn is `full`, the source's selection is listed, and the commit says
`listing: complete` with no error and `counts.listed` above zero. Any other commit that
carries one is refused whole with 422 and writes nothing, so a listing that failed or
came back empty retires no copy. A commit carries at most
`LOOM_KNOWLEDGE_SOURCE_RETIRE_DOCUMENTS_PER_PASS` observations and never more than 500,
the bound of one bulk delete. A document the source holds no copy of is ignored; under
the Postgres authority a copy whose newest commit still waits on its publication counts as
held. Except on a last commit that reports revoked access (below), the copies are
retired in one bulk delete under the turn's lease, with one `knowledge.delete` audit row
that carries the source id, the count and the reason `reported`, before the checkpoint
is written: a checkpoint never moves past a removal that was not applied. A copy a legal
hold covers is kept, with a deferral the hold's release runs. A reported copy has no
retirement queue entry, except on a revoked last commit, whose entry covers every copy of
the source: so on any other commit, when the holds cannot be read, or a hold placed
since the read refuses the delete, the commit is refused with 503 `HOLDS_UNREADABLE`
before its checkpoint is written, and the next turn reads again from the checkpoint
before it. A copy past the source's retention that the retention funnel already removed
stays removed, and the retry no longer counts it. The answer's `retired` is the number of
copies retired, and the source's `sync.removed` is the total its turn's commits retired.
A worker reader whose upstream marks each document it deletes sends no `absent`
observation at all, so a copy its listing no longer names stays: a table profile with
`deletion_mode: column` ([the table reader](source-mapping.md#the-table-reader)). One
with `deletion_mode: snapshot` reports absence only after a listing whose row counts held
while it was read, under the share below.

**A retirement over the share is held.** A listing that comes back short for a reason
the reader cannot see, such as a filter changed at the host or an account that lost a
folder, would retire every copy it no longer names. So a turn retires at most a share of
its source by `absent`: `LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX` (default 0.10) of the
documents the source holds, as the observations count them: an email thread once,
whatever its parts, though its retirement takes every part. They are counted once per
turn, at the turn's first commit that carries an `absent` observation, and kept in the
turn's state for its later commits. Once its listing is complete the engine declares the
whole number the listing no longer names as `counts.absent`, from the commit that
carries the first of them on.
The total the rule compares is the larger of that number and the `absent` observations
the turn's commits have carried, so an engine that declares nothing is still bounded:
its commits are applied until the observations pass the share, and no further. When the
total is above the share, rounded down, and the source holds at least 20 documents, the
commit's `absent` observations are not applied. Nothing is refused: the commit is
recorded, its `gone` and `denied` observations are applied and are not counted, the turn
ends `ok` and renews `verified_at`, and the answer carries the total as `absent_held`.
An engine that reads `absent_held` above zero sends no further `absent` observation in
that turn. The state row keeps `absent_held` and `copies`, which `knowledge.source.list`
shows in `sync` beside `last_full_at`. Each commit that carries an `absent` observation
writes both again. The last commit of a turn that carried none sets them to zero when
its listing is the evidence an `absent` observation needs: full, complete, without an
error and naming at least one document, and the commit carries `absence_checked`,
which says that the worker's absence check ran to its end, and no `absence_cut`, which
says that the turn's time ended inside it
([source mapping](source-mapping.md#the-engines-turn)) and leaves `sync.cut_reason`
`absence_check`. So a listing that recovers clears the hold, and one that comes back
empty leaves it. A full listing that reaches its end in a call that resumed it from a
checkpoint leaves it too: the engine takes such a listing as no evidence of absence,
runs no check and sends no `absence_checked`. A worker that does not send the field
leaves it in the same way, until a worker that does ends a listing whose check ran. The
last commit of a turn whose reader retires no copy by absence, a `column` table, sets
both to zero whatever its listing: it carries `absence_retires: false`, and no listing
of that reader reports a held copy again, so nothing is left for a person to accept.

`knowledge.source.sync_now` with `accept_absent` accepts the loss. It is taken from the
callers that may remove the source, the subject that assigned it and an org admin of its
org (`SOURCE_MANAGED_BY_REGISTRANT` for anyone else), always writes a request of its own in
place of one that waits, and asks for a full turn. The acceptance is stored as the stamp
of its request and is read only while that request is the one stored, so it belongs to
the one turn that starts with the request and is cleared with it when that turn's
listing completes or the turn fails. A turn that was claimed before the request does not
own it and is held as before; one that was full only by the request the acceptance
replaced is no longer full, so its commit that carries `absent` is refused as any such
commit of a turn that is not full, and the accepted turn runs next. A source that is not
assigned to a worker subject holds no retirement, and takes `accept_absent` as `full`.

**The share is judged per partition.** An upstream that keeps its documents in
containers or regions loses them one partition at a time: a region withdrawn upstream
leaves the listing while every other region stays whole. Judged against the whole
source, a vanished partition of a tenth of the documents would hold every other
partition's retirements with it. So a worker puts each document with the `partition` its
reader names, such as the value of a table profile's `partition` column, and the server
stores it in the copy's metadata as `source_partition`; `stored` answers each copy's
partition. The worker sends `partition`, on a put or a batch's entry, and
`counts.absent_by_partition` only to a server whose claim answer lists `partitions` in
`server_features`. A put of a copy the source holds at the same revision and text under
another partition rewrites the copy's row alone and is answered `unchanged`; a batch's
entry under another partition is written whole and answered `stored`, as at another
revision. The engine sends that put once, when the partition its reader names differs
from the stored copy's, and counts it within the turn's `documents_per_turn` as any
change. A `partition` column added to a source's reader therefore puts every copy again
once, `documents_per_turn` a turn: a put embeds nothing for it, and a batch writes the
copy whole.

The share is judged per group of documents, counted as the share above counts them: an
email thread once and the turn's access probe never. Each partition of 20 documents or
more is a group of its own, the 256 largest at most, and every other document, of a
smaller partition or of none, is pooled in one group named ''. A source with no
partition of 20 documents is one group and is judged whole, as above. The groups are
measured once per turn, at its first commit that carries an `absent` observation, by one
statement that counts the source's documents per partition, and kept in the state row
for the turn's later commits (`absent_groups`). An observation's group is that of the
copy it names, read from the copy and never from the commit, so a worker cannot spread
one partition's losses over others. A source judged whole counts every observation in
its one group, one of no copy of the source included. In a source with partition groups,
an observation of a copy the read finds none of counts in no group (`absent_unfound`)
and is held while any group is held: a commit retried after its retirement landed names
copies already retired, and under the Postgres authority an observation can name a copy
whose commit has not reached ClickHouse yet. A group's total is the larger of the count
the engine declares for it (`counts.absent_by_partition`, with what `counts.absent`
declares beyond the named partitions pooled) and the observations of its documents the
turn's commits have carried (`absent_seen_by`). A group above the share of its own
documents, of 20 or more, holds its observations, and the other groups' are retired in
the same commit. The answer's `absent_held` is the sum of the held groups' totals and
`held_partitions` names each held group with its absent count and its documents; an
engine that reads a partition there sends no further observation of its copies and goes
on with the others. The pooled group's name stops only the copies of no partition: the
engine does not know which smaller partitions the server pools with them, so it goes on
reporting their copies and the server holds each of them. For a source judged whole
`held_partitions` is empty, and `absent_held` names the hold as before. The state row
keeps the held groups in `held_partitions`, which `knowledge.source.list` shows as
`sync.held_partitions` and the source's overview lists line by line. `ops.incidents`
counts the held partitions of the org's worker sources in `sources.partitions_held` and
names the latest few in `sources.partitions_held_sample`; neither makes the answer
`degraded`. A held partition does not fail its source, and `accept_absent` accepts every
held group's loss for the next turn.

**A put a required suite holds.** A put of new text under an address a
[required regression suite](regression-suites.md#every-write-of-a-document) covers is
answered 409 `CHECKS_REQUIRED`, and the worker keeps nothing of the refusal. The put
handler records it in the source's sync state, under `checks_held`, in the mapping a
synced source's held file has: the copy's address, the `content_sha256` results are
recorded under, the suite, its revision and what its results say. The entry is built
from the refusal as the server holds it, so it carries the state and the counts
whatever the caller was served. `knowledge.source.list` and `inspect` serve the record
as `sync.checks_held` (the first 20 by address) and `sync.checks_held_total`, to every
reader of the namespace but, of a source whose copies live in the namespace, one whose
labels may hide a document of the namespace, or could not be read; a token narrowed below
the namespace reads no state and no counts.

- **The key.** An entry is keyed by the 64 hex characters that end the copy's address.
  It holds no document id and no upstream revision, each of which may be 2,048 bytes:
  the worker decides what it sends, so nothing reads a revision. The state holds
  counts, codes and, for a held put, the address, the hash and the suite's name; never
  a document's id, title, link or text.
- **What removes an entry.** A later put of the document that is admitted, answered
  `stored` or `unchanged`; a commit whose `observations` name the document; a full
  listing that completes without a held put of the document, because the document left
  the upstream or its upstream text is the stored copy's again; and, for every entry,
  a turn that ends `revoked`. `too_large`, `over_cap` and `over_budget` change nothing.
- **The mark and the sweep.** A full listing spans turns of `documents_per_turn`
  uploads, so no turn id says which entries a listing saw. A held put of a turn that
  lists everything marks its entry (`listed`), and a held put never clears a mark. The commit that records a
  completed full listing keeps the marked entries and clears their marks. A turn that
  ends `partial` or with an error sweeps nothing, so an entry marked by a listing that
  did not complete survives one completed listing more. A full listing that sends no
  put for a document (the source is at its cap, the model gateway refused, the fetch
  failed) drops its entry, and the next put that is held records it again.
- **The bound.** The record holds 500 entries. Past it a held put of a full turn is
  counted (`checks_held_over_pending`) and not recorded, and the sweep serves that
  count as `checks_held_over`, which `sync.checks_held_total` adds. A held put of any
  other turn past the bound changes nothing and is counted by the next full listing.
  The count is exact after a full listing that completed without starting over, and an
  estimate until then.
- **The write.** The change is computed first on the state the turn's proof read, with
  no statement: an admitted put of a document the record does not name, and a repeated
  hold of an unchanged, marked entry, take no lease and write nothing. A put that
  changes the record waits at most one second for the namespace's source lease, proves
  the turn again, reads the state again and applies the change to that read, so a
  commit that landed since the proof keeps its checkpoint, and no record lands for a
  source a removal or an erasure retired. That is the lease, two reads for the proof,
  one read of the state and one insert. A full listing writes the state once for each
  held entry it reaches, and a turn that lists changes once for each new or changed
  entry; at the bound the state row holds about 170 kB of JSON, which the turn proof,
  the claim and the two status reads read. The sweep, the observed removals and the
  clearing ride the commit's own write.
- **A record that cannot be written changes no answer.** The refusal is the gate and
  the record is a report: a lease busy past a second, a lost claim, a lease store or a
  ClickHouse that cannot answer are logged by exception type, with no address and no
  hash, and the put answers what it would have. The next put of the document, or the
  next full listing that completes, sets the record right.
- **No release between puts.** An entry's suite, revision, state and counts are those
  of the document's last held put. Once results are recorded the document is written
  by the next listing that names it: the next full listing, or at once after
  `knowledge.source.sync_now` with `full: true`.

**Revoked access.** Under the namespace's source lease, a last commit with
`error: access_revoked` queues a retirement entry with `reason` `revoked` and writes the
status `revoked`. Outside that lease, so that no other write of the namespace's sources
waits for it, it then retires the source's copies for at most 10 seconds under the
turn's lease and releases the lease. A retry of that commit is answered and leaves the
lease to the request that retires. The `knowledge_source_retire` worker retires what is
left, as for a removal. The copies such a commit's `observations` report go with the
rest, once the status is written, so legal holds that cannot be read do not refuse it.
Before the rest, the request removes for good, through the retention funnel, those of
them past the source's retention that no hold keeps, as any other commit does. A copy a
hold covers stays, and the entry stays queued until the copy is gone: the request's own
pass records a deferral for it, while on a mirrored source the worker's later passes
record it `cancelled`. `sync.removed` counts every copy the source held when the entry
was queued, counted as `documents_pending` is. The row stays active and keeps its name;
`reconnect_required` retires nothing.

**Who a copy names.** A copy carries the sync worker's actor,
`worker:knowledge-source-sync`, not the actor of the token that uploaded it. This is
the one exception to the rule that a row's `actor` is the caller's
([invariants](memory-architecture.md#invariants)). The server sets it, never a request
field: in the `put` handler after the turn is proved on an assigned source, and in the
two jobs that hold the source's turn lease (below). Ownership, counts and retirement
find a source's copies by that actor inside the source's key range, and a document a
member wrote at an address of that form keeps the member's actor, so one fixed actor is
what keeps the two apart whichever worker subject the source is assigned to. The row
still names who uploaded it: its metadata holds the worker subject as `source_worker_subject`. A
writer's re-save of a copy's own text keeps the sync's actor on the row, so it is held
to the copy's `source:*` tags and to the `source_*` keys of its metadata
(`SOURCE_TAGS_LOCKED`, `SOURCE_METADATA_LOCKED`): what a row of that actor says of its
source is what the sync recorded, and a search hit's `synced_from` reads it from there.
A copy is `imported`, so the mining workers, which read conversation content, never
mine it.

**A job under the turn lease.** Two jobs write a source's copies without a turn: the
media job that writes the transcript of a worker's audio or video original, which a
proved turn's put queued, and a namespace admin's mail upload for a mailbox ([mail
sources](../guides/mail-sources.md#uploading-mail)). Each holds the source's turn lease
while it writes, so no turn writes beside it, and writes as the sync worker's actor. A
mail upload's copy is the source's own: the reads scoped to that actor, the renewal of
its list at a turn's end once it is off its mailbox's members or half the source's bound
old, and the source's removal treat it
as every other copy, and a document a member wrote at its address keeps the member's
actor, so the upload's write there is refused (`source_address_taken`). The uploader is
recorded in the audit log instead: one `knowledge.ingest` row for each part the job
stores, written as soon as the part is stored, so a job or a thread's write stopped later
leaves no stored part without one, under the uploader's actor, naming the source, the
part's address hash, the mailbox's hash and the job. The
copy itself names nobody who uploaded it, so no erasure has to find the uploader on it,
and the audit log outlives every erasure.

**Pacing.** The worker calls its upstream itself, so a turn paces its reader's steps,
each a page of the listing, a fetch, or a removal or move check, to a share of the worker
connection's upstream budget rather than drawing one request at a time. The share counts
a step once: the few steps that send more than one request send the rest at the reader's
own pace ([remote holders](upstream-budgets.md#remote-holders)). Every claim answer
lists the protocol words the server serves in `server_features`, `budget_reservations`
among them; the worker sends a budget field after its claim only to a server that lists
it, and every claim sends `budget_want_rps`, which a server without shares ignores. A
claim that sends it reserves the turn's share under the turn lease and answers it in
`budget`. `stored`, `put` and `commit` renew it when they send `budget_want_rps`, and
`renew` renews it while the reader holds a page and no other exchange is due: it proves
the turn as `stored` does and writes nothing of it, so the next commit's `seq` is the one
the turn expects. `put`, `commit` and `renew` may report the upstream's rate-limit
answers the turn met (`rate_limit_answers`), which the budget learns before it answers
the share; a rate limit of the upstream ends the turn, and the worker reports it on the
last commit, which releases the share. A `renew` answered 404, by a replica of the build
before, or 429, by the poll bucket, holds the worker for one share's length or the wait
asked, then it renews again: neither ends the turn. The worker logs one line for each
turn a share paced, `budget: rps=<r> renewals=<n> paused=<s>s`, and never a claim or a
header value. A reader whose upstream answers no rate limit, the table reader, paces only
to a rate a namespace admin declared, which the share's `declared` says.

**When a source is due.** The schedule is pure
(`server/knowledge/domain/source_worker_schedule.py`). A source is due at once when it
never ran, when its last listing stopped part-way, when its registration changed since
its last turn, or when `sync_now` set a request; otherwise one interval after its last
turn ended. A `failed` source's back-off still holds when its registration changes;
`sync_now` does not wait for it. The interval is `LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS`, or
`LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS` for a listed container whose reader
cannot ask for changes since a time. A turn is `full` when a request asked for it, the
registration changed, or no full listing completed within the full interval; a full
listing that stops part-way stays owed. A push source's turn is full only when a request
asked for it: only its owner lists it, so neither the age of its last full listing nor a
registration change makes an incremental session's turn full
([documents an owner's service pushes](../guides/document-worker-as-a-service.md#documents-an-owners-service-pushes)).
The source that waited longest is claimed first; a claim that names a source (`name` and
`namespace`, the name read as `sync_now` reads it) is offered that source alone. `claim`
answers `retry_after_s`, between 15 seconds and the sync interval, when nothing is due,
and 15 seconds to a claim that names a source another turn holds, since that turn may end
at any moment.

| How the turn ended                                                         | `status`            | `reason` | Next turn                                                                                  |
| -------------------------------------------------------------------------- | ------------------- | -------- | ------------------------------------------------------------------------------------------ |
| `listing: complete`, no error                                              | `ok`                |          | After the interval                                                                         |
| `listing: partial`, no error                                               | `importing`         |          | At once                                                                                    |
| `reconnect_required`                                                       | `needs_reconnect`   |          | After the row changes or `sync_now`                                                        |
| `tool_not_allowed`, `server_off`, `mapping_changed`, `api_version_changed` | `blocked`           | the code | After the row changes or `sync_now`                                                        |
| `rate_limited`, `upstream_unavailable`, `timeout`, `protocol`, `internal`  | `failed`            | the code | After the interval doubled per failure, six hours at most; `sync_now` does not wait for it |
| `access_revoked`                                                           | `revoked`           |          | Only after the source is assigned again                                                    |
| `upstream_disabled`                                                        | `upstream_disabled` | the code | After the row changes or `sync_now`                                                        |

A status that waits for a person is pinned to the row version it was decided on, so
assigning the source again offers it once more. The documents a turn leaves out because
the source reached `max_documents` or the model gateway refused their embedding call are
counts (`over_cap`, `over_budget`), not a status: the source stays `ok`, and
`sync.unconverted_reasons` carries them. `sync_now` on an assigned source records the
request under the namespace's source lease; a turn clears the request it started with,
when its listing completed or it failed, and leaves one made during the turn for the
next. A `sync_now` with `full` over a plain request that waits records a full request,
stamped then, in its place, or, while a turn that started with the plain request runs,
beside it as `full_again`, as an exclusion's request is recorded
([a source's exclusion list](#a-sources-exclusion-list)). A paused source is not claimed
and refuses `sync_now` by name: `SOURCE_PAUSED` (409), with a message that names the
resume. Its open transcriptions of the worker's originals wait `source_busy`, reading and
writing nothing, until the resume ([source media jobs](#source-media-jobs)).

The subject that assigned the source pauses and resumes it with `knowledge.source.update`
(`paused`), under the rule a re-sent assignment has: anyone else, a platform admin
included, is answered `SOURCE_MANAGED_BY_REGISTRANT`, and a value the assignment already
holds writes nothing. A pause needs the writer role. A resume restarts the worker subject's
writes, so it needs namespace administration, the role `worker_assign` needs: the assigning
subject without it is answered `AUTH_INSUFFICIENT` (403). Nothing verifies a paused source,
so the copies it holds [expire](#copies-of-a-connection-nobody-verified): the pause answers
`copies: expiring` with `copies_withheld_at` and `copies_delete_at`, the two times the
source's list entry shows, or `copies: none` when it holds no copy the caller's labels let
it read. The pause decides what it answers before it is stored, and to a caller whose
labels may hide a document of the namespace, or could not be read
(`served_counts.counts_whole`), it answers `expiring` with the two times and
`counts_withheld` true, with no count read, as a removal answers `retiring`; it never
refuses for the label scope. A resume answers `copies: kept`. `inspect` answers the assignment's `ref`,
`generation`, `profile_digest`, `selection` and `changed_since` to the subject that
assigned it, in `assignment`.

The seven ops have their own rate classes, apart from the knowledge buckets a reader
draws from: `source.worker.poll` for `claim`, `stored` and `renew` (20 burst, 2 per
second per namespace; 200 and 40 per org) and `source.worker.write` for `commit`, `put`,
`put_batch` and `put_identities` (40 burst, one per two seconds per namespace; 200 and 20
per org), so a fleet of agents that each poll one namespace is bounded by the org and
never by one agent's readers. A claim skips the gate's namespace check, so its handler
draws the poll's buckets before it reads anything. An agent's claim draws the namespace
bucket on the agent's own namespace. The claim of a subject that is no agent's draws a
slot of the caller's own in its place, keyed on the token's org and subject, so one
worker's polls spend no other's. The other six ops are drawn by the transport, as for any
op that names a namespace.

### Removing an assigned source

`knowledge.source.remove` of an assigned source is accepted from the subject that
assigned it and from an org admin of its org on a token it uses itself
(`authz.org_reach`). Any other caller, the namespace's administrator, a platform admin
and a scoped or delegated token or third-party session of an org admin included, is
answered 403 `SOURCE_MANAGED_BY_REGISTRANT`. Its copies always go: restorably, or for
good with `delete_documents`, which reaches its key range in the namespace and in the
namespace's mirror whatever its access, so the copies a switch left at the previous home
go too ([removal and retirement](access-lists.md#removal-and-retirement)).

A copy lives at `source-doc:<source id>:<sha256 of the host's document id>` and carries
the sync worker's actor. So what a source owns is one key range of `loom.documents`,
found by the source's id: ownership, counts and retirement read that range and that
actor, never the `source:<name>` tag. A document a member wrote at an address of that
form carries the member's actor and is never retired. A source assigned again under a
name takes a new id, so it owns none of the earlier source's addresses.

Under the namespace's source lease the request writes the row inactive and queues one
retirement entry with `reason` `removed`, filed under the namespace itself. It then takes
the source's turn lease and retires the copies in pages of up to 500, the bound of
`knowledge.bulk_delete`, for at most 20 seconds. Each page is one commit and one
`knowledge.delete` audit row that carries the source id, the count and the reason. Under
the Postgres authority the copies also include those a sync turn committed whose
publication to ClickHouse is still owed or parked: each is retired from its newest commit,
in pages after the ones ClickHouse lists. The answer's `documents_pending` is the number of
copies still live. Under the Postgres authority it adds the owed copies left: it can count
a copy twice or count one whose tombstone is not yet published, and past 500 owed copies it
is a lower bound. A caller whose labels may hide a document of the namespace is answered
null with `documents_withheld`: the pages go in address order, hidden copies included, so
which copies it reads are left depends on the hidden ones
([labels](labels.md#counts-over-every-document)). A sync turn in flight holds the turn lease, so
the request retires nothing and the worker finishes. A lease or a page that fails in the
request is logged and the request still answers the count: the row is already inactive and
the entry queued, so the removal stands and the worker finishes. The op's latency budget
prices this request as its `assigned` shape, apart from every other removal.

The `knowledge_source_retire` worker retires the rest the same way, under the turn lease and
inside its pass bound. It clears the entry only when the entry is older than a sync turn's
bound plus 60 seconds (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS` + 60 s), so that a turn
begun before the removal cannot write a copy after the entry is gone; when no sync-written
head of the range, tombstone or live, still waits on its publication (Postgres authority
only, read first), so that an owed live version cannot land in ClickHouse after the entry is
gone with nothing over it; and when a scan of the range finds no live copy. A retirement's
tombstone that stays parked keeps the entry pending until an operator publishes it
([knowledge documents](storage-authority.md#knowledge-documents)), as does one owed in an
org that is not active. While the entry is pending, a source of that name is refused with
409 `SOURCE_RETIRING`, by `worker_assign`, `add` and the sealed registration alike. Once it
is cleared the name is free. Retiring a namespace's sources queues the same entry for each
assigned source, and the namespace's erasure removes the entry with the namespace's other
state.

No search hit and no read of a copy remains when `remove` returns, for a source of up to
about 5,000 copies with no sync turn in flight. Otherwise none remains within one turn's
bound plus one retirement pass: `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS` plus
`LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS`, 600 s plus 900 s at their defaults. A
retirement worker that found its queue empty sleeps its idle interval before its next
pass, so the bound is that interval when it is the longer one:
`LOOM_KNOWLEDGE_SOURCE_SYNC_IDLE_INTERVAL_SECONDS`, 1800 s at its default.

### A source's exclusion list

A source reads whole folders, spaces or tables, so a deleted copy returns with the next
turn. `knowledge.source.exclude` records the refusal instead: the documents a source
must not hold. It serves a source whose copies live in the namespace itself, one
assigned to a worker subject and one shown to every reader of its namespace, and a
mirrored source the sync worker writes into the namespace's mirror. A mirrored source's
list is read by its turns alone: each reader's own access decides what the mirror shows,
so its entries keep a copy's mirror address and no title or upstream id, and
`knowledge.source.inspect`, which every reader of the namespace calls, shows none of
them. A namespace admin lets one back in by its address. Every live process must enforce
the list before it changes, since a build before this one writes an excluded mirror copy
back (503 `OVERLOADED`, reason `rollout_incomplete`;
[rolling upgrades](rolling-upgrades.md) rule 522).

**The row.** The list is one row of `loom.code_index_state` in the source's namespace,
keyed `knowledge_source_exclusions:<source name>`. `state_value` is the id of the source
the list was written for and `detail` a JSON list of `{source_uri, document_id, title}`:
the address of the source's copy, the upstream's id from the copy's metadata (the
address where the copy names none) and the copy's title. A copy that carries a label
column (a label set or a removal entry) is listed by its address alone, both other fields
empty, as a mirrored copy is: the list is shown to every reader of the namespace, and
such a copy only to the readers its label admits. It holds at most 1,000 entries
and 256 KiB; a call that would pass either bound is refused with 422 and writes
nothing. A read is one statement on the table's sort key. A list stored under another
source's id is read as no list, so a source assigned again under a removed one's name
starts with none, and removing a source, or retiring it with its namespace, writes its
row empty. The namespace's erasure deletes the row with the namespace's other state
(`code_index.purge`); the residue census counts no row of that table, so the step's
own delete is what removes the titles. Under the Postgres authority the list is a row of
Postgres `knowledge_source_exclusions` keyed by the namespace and source name, with the
same source id and detail, read by that key and deleted by the namespace's erasure in
`pg_knowledge_sources.retire`; the first boot copies each list there
(`heads_copied:knowledge_source_exclusions`).

**The op.** The caller names documents by the address of the copy, never an upstream id.
Under the namespace's sources lease the op reads the source, applies the gate of
`knowledge.source.remove`, reads the live copies at the addresses in `add` by one
statement (`source_uri IN` the addresses, inside the source's key range for an assigned
source, by its `source-id:<id>` tag in the mirror for a mirrored one and by its
`source:<name>` tag otherwise, under the sync worker's actor), and refuses with 422 an
address that is neither such a copy nor on the list. Of a source whose copies live in
the namespace, the copies are read under the caller's label scope, with the store
figures of the request held back: a copy that carries a removal entry the caller does
not hold answers as an address that holds nothing, refused with reason `not_a_copy`,
neither listed nor retired, and of an email thread the parts the scope leaves out are
neither retired nor named in the answer, nor read for its other parts or title when the
first part is one; the source's next claim retires them ([labels](labels.md)). It then
writes the list and retires the copies it found through the retirement path, one
`knowledge.bulk_delete` where the copies live (the namespace, or a mirrored source's
mirror) and one `knowledge.delete` audit row with the reason `excluded`, none for a
mirror, whose counts are withheld. The list is written before the copies are retired, so
an upload that reads the list from then on stores nothing. An entry taken off the list
with `remove` records a full sync request, which stores the document again. The request
is recorded before the list is written: a call that fails between the two writes still
finds the entry when it is sent again, and so asks for the turn. An assigned source's
request is stamped when it is made, so a turn already running does not take it as its
own. When that turn started with a request that still waits, the stamp it claimed with
is kept, since its commits read from it whether the turn is full, and the state records
`full_again` beside it: the turn's last commit clears its own request and writes the
other as a full request stamped then, which the next turn answers. The op's own audit
row carries the source and the counts, never an address, an upstream id or a title, and
keys the entries it lists, an email thread at its first part's address; a mirrored
source's row holds no count and no hash ([labels](labels.md#counts-over-every-document)). A
caller without the writer role on the namespace is refused by the namespace gate (403),
whether or not the source exists.

**The turn ops.** `knowledge.source.worker.put` reads the list after it has proved the
turn and checked the upload: for a listed address it writes nothing and answers
`unchanged`, a status every worker already handles. It answers `unchanged` the same way
for a version a person erasure's keep-out holds, and retires the source's copy at the
address with the reason `kept_out`
([speaker erasure](speaker-erasure.md#upstream-ids-forms-and-change-history)).
`knowledge.source.worker.claim` reads the list under the turn lease before it answers a
turn and retires every live copy at a listed address in the source's key range. The op
does not take the turn lease, so an upload that passed its check before the document was
listed can still write its copy; the claim of the next turn retires it. The same claim
retires a copy written through a replica that does not read the list.

**What the worker skips.** A claimed turn's `excluded` holds the `document_id` of each
entry whose address is the one the source stores that id at, from the read of the list
that retired the copies: an entry at any other address, or listed by its address alone,
is left out, so the worker skips only a document whose upload would store nothing. The
worker's engine drops those ids from every page of the listing before anything else. A
dropped document is not asked for among the source's copies, not fetched, not uploaded
and in none of the turn's counts, so it takes none of the turn's `documents_per_turn`;
it is never reported `gone`, and a full listing is no evidence that it is `absent`. The
engine keeps no list: each turn reads the one its claim answered, so a change to the
list holds from the source's next claim. A worker that does not read `excluded` uploads
the document and is answered `unchanged`; a claim answered without the field skips
nothing, and the upload's answer decides. So does an entry listed by its address alone,
a labelled copy's, which names no upstream id: the worker fetches and uploads that
document each turn, and the put answers `unchanged`.

**A list that does not decode.** A row whose `detail` is not the list the encoder
writes (not JSON, not a list, an entry without exactly the three text fields, a
repeated or empty address, more than the bounds, or a list with no source id) is never
read as empty. `claim` skips the source and names it in `attention` with `blocked` and
`exclusions_unreadable`; a `put` in a running turn releases the turn's lease and
answers `CLAIM_LOST`; `knowledge.source.list` and `knowledge.source.inspect` show the
same status and reason. A call of `knowledge.source.exclude` writes the row again from
the documents it names, which ends the state.

**What the sync worker's own sources get.** For a source shown to every reader of its
namespace the op keeps the list and retires the copy, and the sync worker's turn stores
no document at a listed address. The turn asks one predicate before it fetches a
document and again before it writes one (`_may_write`): the address holds no document
of another writer and is not on the source's list, which is read fresh each time by one
statement on the table's sort key. A listed document is counted among the turn's
skipped documents and costs no fetch. A list that does not decode fails the turn at
the first document it would fetch, with the error `exclusions_unreadable`: nothing is
stored and the turn's stamp stays, so the turn after the list is written again lists
the same documents. The list does not decide a retirement: a live copy at a listed
address is still the source's to retire when the upstream stops serving the document.
A copy that is live at a listed address (written through a replica that does not read
the list, or by a write that passed its check before the document was listed) stays
until `knowledge.source.exclude` names its address in `add` again, which retires it.

### Copies of a connection nobody verified

An assigned source's copies are served for a bounded time after its connection was last
verified: `LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_MAX_AGE_SECONDS`, 604,800 s (seven days) at
its default and never under 3,600 s. The time counts from `sync.verified_at`, the last
turn its worker subject ended without an error, or from the source's creation when no
turn ever ended so or the source has no state. Past the bound the
`knowledge_source_retire` worker queues a retirement entry with `reason` `expired`, and
the queue retires the copies as it does for a removal.

A second bound withholds the copies and deletes nothing:
`LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_WITHHOLD_SECONDS`, 129,600 s (36 hours) at its default
and never under 3,600 s, counted from the same time. The smaller of the two bounds
withholds. The default is 36 hours and not a day because a container listed in full once
a day renews `verified_at` once a day: at a bound of a day, one missed turn would
withhold every copy of a source whose worker is healthy.

Past the bound every served read answers as for a document that does not exist. A search,
a list and every answer ranked from the chunks leave the copy out. A read of one document
(`knowledge.get`, `knowledge.outline` and its read of one section,
`GET /v1/knowledge.download`, a citation check, `knowledge.dataset_get`,
`knowledge.dataset_approve` and `knowledge.query`) answers what it answers at an address
that holds nothing. `knowledge.dedup_list`, the documents `knowledge.inspect` names and
the documents a draft of `namespace.tune` names leave it out, and so do the facts a
decision shows of the document it was mined from. `knowledge.reads` counts the
`knowledge.get` calls of the event log at any address, so it reports those at a withheld
address as it reports those at an address that holds nothing. `namespace.worklist` lists
an open report about a withheld copy with no address, as for a document the namespace no
longer holds
([reports in the worklist](../features/namespaces-and-sharing.md#reports-in-the-worklist)),
and neither lists nor counts its stale sections or the agents' drafts of it; the weekly
reminder and `namespace.list_mine`'s review counts leave those drafts out too.
`knowledge.access.explain` answers `copy_withheld` for the copy and counts it for no reader
([explaining access](access-lists.md#explaining-access)), and `knowledge.source.locate`
answers `withheld` for it only at an address the entry gives, never one it finds by its
stored link ([check a link](#check-a-link)). The rows are not changed,
so the copies are served again once a turn ends without an error, with no upload and no
embedding: by the next request on the process that took the worker's commit, and within
30 s on every other.

The address decides: a document a member stored under the source's address prefix
(`source-doc:<source id>:`) in the source's namespace is withheld with the copies and
stays stored. An address of any other form is never withheld with the copies; a source
set to withhold leaves its own documents out by their tag
([a source past its deletion bound](#a-source-past-its-deletion-bound)).

A withheld copy is still seen by the readers that do not serve it, each for one reason:

| Reader                                                                                                                  | Why it sees a withheld copy                                                         |
| ----------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| The worker subject's page of stored copies and its turn                                                                 | A turn that verifies again uploads only what changed.                               |
| Erasure, and the erasure export                                                                                         | A withheld copy is stored content, so an erasure covers it.                         |
| The retirement worker and the sync passes                                                                               | They retire and reconcile the stored rows.                                          |
| A write at the address, a move, a restore                                                                               | A write goes over the stored head, as at a served address.                          |
| The CLI's offline commands                                                                                              | They run on the operator's host and serve no request.                               |
| Totals (`knowledge.inspect`, health, the limits) and the figures of `namespace.tune`                                    | A count of stored rows names no document.                                           |
| Reads of a mirror namespace                                                                                             | A mirror namespace holds no assigned source, so nothing in it is withheld.          |
| A store read inside a reader that applies the bound                                                                     | Its caller dropped the address or the row before or after the read.                 |
| The label note of a stewardship assign or review (`document_reads.note_documents`, `document_heads_split` with `noted`) | It answers nothing; the labels it notes only narrow who lists the call's audit row. |
| A legal hold's coverage, its refusals and its admin's list of what it preserves                                         | A hold preserves a withheld copy as any other.                                      |
| The bound itself: the tags it reads of addresses its caller holds                                                       | They decide which of those addresses a read leaves out.                             |

`tests/unit/test_document_store_readers.py` lists every function that reads the document
tables as applying the bound or as one of these. A statement an analyst runs against the
tables is not covered: the bound is applied by the served operations, not by the tables.

A process reads a namespace's assigned sources and their `verified_at`, with the
switches to `mirrored` whose namespace copies still wait for their retirement, at most
once in 30 s, and compares them with the bound on every request, so a changed bound
applies to the next request. The process that took a turn's last commit or a switch reads
them next with sequential consistency. A request that cannot read them, or whose
namespaces not yet kept hold more than 10,000 assigned sources or switches, leaves out
every address under `source-doc:` in the namespaces it reads, and its `degraded` notes
say `knowledge: copy_stamps_unread`; `knowledge.access.explain` refuses 503 instead, since
an unread stamp is no evidence that a source went unverified.

The [weekly reminder](stewardship.md#reminders) of a namespace that named a reminder inbox
counts the sources whose copies are withheld and gives the earliest time a deletion is
due (`sources_withheld` and `sources_delete_at` in the task's `waiting` map). One such
source causes the week's task. The task names no source and no document.

`knowledge.source.list` and `knowledge.source.inspect` say when each bound is reached and
what is withheld now, in the `sync` block of an assigned source whose assignment decodes,
paused or not and whatever its status:

| Field                | Value                                                                                                                                                                                                                        |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `copies_withheld_at` | When the copies stop being served unless the worker verifies the connection first: the time the bounds count from plus the smaller bound, ISO UTC to the second. A time in the past has happened.                            |
| `copies_delete_at`   | When the copies are deleted unless the worker verifies the connection first: the same time plus the copy age bound. Once it has passed, `copies_expired_at` says when the retirement was queued.                             |
| `copies_withheld`    | How many live copies of the source that the caller's labels let it read are withheld now, 0 when there is none. `null` for a source that is not withheld, for one past its deletion time and for every other kind of source. |

In `copies_withheld`, and in the list's `copy_counts.withheld_sources`, a source is
withheld while `copies_withheld_at` has passed and `copies_delete_at` has not. A source
past its deletion time is told by `copies_expired_at`: counted as withheld, it would stay
marked for as long as it exists, for copies that are gone. A withhold bound at or above
the copy age bound gives two equal times, and no source is then withheld: its copies are
served until they are deleted. The fields say what a person is shown and decide nothing
about serving: a read leaves out the copies of a source past either time until a turn
verifies it or the queue retires them.

`copy_counts.withheld_sources` counts by time alone, so a withheld source that holds no
copy counts, with `copies_withheld` 0. The numbers of one list come from one statement
over the withheld sources' own key ranges, grouped by the source id each address names:
what it reads follows the withheld sources, the granules their key ranges lie in, and
does not grow with the copies a served source holds. A list with more than 500 withheld
sources runs one such statement for each 500, and a list with none runs none; `inspect`
counts its one source's key range. The number is of the copies the worker wrote: a
member's document under the source's address prefix is withheld with them and is not in
it. A copy can carry a removal entry, and the number leaves out one the caller's label
scope of the namespace hides, as a read answers it missing; the request holds its store
figures back before the count ([labels](labels.md#reading-labelled-rows)).

The same block says whether the source's own rhythm is slower than a bound:

| Field                  | Value                                                                                                                                                                                                             |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `verified_gap_seconds` | Seconds between the source's last two turns that ended without an error. Until the first turn of its second pass, the seconds between turns its schedule gives ([when a source is due](#a-worker-subjects-turn)). |
| `outside_bound`        | `withhold` when the gap is above the smaller bound: the copies are withheld between turns. `delete` when it is above the copy age bound: they are deleted and imported again between turns. Empty when neither.   |

The gap is one number in the source's sync state (`verified_gap_s`), written by the commit
that ends a turn without an error, as the whole seconds since the verified time it
replaces. A first verified turn has no earlier time and writes none, so the source is
judged by its schedule until its second. A turn that goes on with a partial listing is
due at once and belongs to the same pass over the source, so it keeps the gap that pass
began with when that is the longer, and writes none when that pass is the source's first;
the first turn of the next pass replaces it. A
turn that ends with an error moves neither the verified time nor the gap. One long outage therefore flags the source until its next
verified turn, which is what its copies went through. `delete` outranks `withhold`, a gap
equal to a bound is not flagged, and both bounds are read on every call, so a changed
bound moves the flag on the next request. The flag reports a schedule and decides nothing
about serving.

Both times are derived on each request from the registry row, the sync state and the two
live settings, so a changed bound moves them on the next call and nothing is kept on a
replica. The list reads the states itself, and a served read compares the stamps its
process kept for up to 30 s: for that long after a worker verifies, the list can show a
source as served while a search on another process still leaves its copies out.

This is an exception to the rule that Loom deletes only what its writer asked to
delete ([invariants](memory-architecture.md#invariants)): nobody asked for this
retirement. A copy is served to every reader of the namespace on the strength of the
worker subject's last read, and `verified_at` is that subject's own statement, no
evidence of a reader's permission. When the statement stops being renewed, Loom has
nothing that says the documents still exist upstream or that the account may still read
them, so it stops serving them. The exception is narrow by its selection: the entry
retires what a removal's entry does, the live rows of the source's key range
(`source-doc:<source id>:`) that carry the sync worker's actor. A document a person or
an agent wrote carries its writer's actor and is not selected, whatever its address or
tags.

The bound covers three cases:

- **A worker that stopped.** Its sources keep their last status, often `ok`, and no turn
  ends.
- **A connection that waits for a person.** `needs_reconnect` starts no turn until
  somebody reconnects the account. An upstream that withdraws the account's access
  reaches Loom as `needs_reconnect`, so the bound is how long those copies are served.
- **A source blocked by a changed mapping.** `blocked` with `mapping_changed` holds every
  source of that connection at once, so all of them expire together when the mapping is
  not approved within the bound.

A turn that ends with an error does not renew `verified_at`, so a source whose turns
keep failing expires too. A refusal on Loom's side is a count, not an error
(`over_cap`, `over_budget`): a source at its document limit whose turns end clean keeps
its copies. An embedding call not sent for its endpoint is an error, though
(`MODEL_ENDPOINT_INSECURE`): a source whose turns keep ending on it expires, the copies
it stored before included. A paused source is not claimed, so it expires once the bound
passes.

Each pass of the worker reads, before its queue, one page of the active assigned sources
of every org: one statement, 1,000 rows at most, ordered by the org's SHA-256, the
namespace and the name, then one read of the sync states per namespace in the page. For
a source past the bound it reads whether one copy is live and whether a turn holds the
source's lease. A source with no copy gets no entry. A source with a turn in flight is
left for a later pass. For the rest, under the namespace's source lease and behind the
erasure fence, the pass reads the row and its state again, writes `copies_expired_at`
and an empty `last_full_at` to the state, and queues the entry. The row stays active
with its name, status and registration, and the worker does not hold back an `expired`
entry for an active row, as it does a `removed` one. A source whose entry is pending is
not queued again, which would move the age that clears the entry.

While the entry is pending no turn of the source is claimed. The entry is cleared as a
removal's is, once no copy is live and it is older than a turn's bound plus 60 seconds.
The next turn is then a full one: it lists everything, and each document is converted
and embedded again. That import is what an expiry costs.

The scan fails closed and never widens. A read that fails (the page, the states, the
copy read or the lease read) ends the scan for that pass with nothing more queued and
the pass noted `SYNC_FAILED`; the queue still runs. A source that cannot be expired this
pass (its namespace is being erased, or its source lease is busy) is noted the same way,
skipped, and read again on the next sweep.

The scan starts no namespace after 15 seconds of the pass and resumes where it stopped.
Its position (the org's hash, the namespace and the name) is kept in the worker's resume
cursor after the queue's position, in the cursor's second string. A build without the
scan reads that whole string as the queue's position, where it sorts as its start does,
and writes the cursor back without the rest, so during a rolling upgrade the queue reads
the same page and the scan starts over
([rolling upgrades](rolling-upgrades.md#the-rules), rules 4 and 81). A
deployment with more than 1,000 assigned sources is swept over several passes, one page
each, a sync interval apart; the worker idles only when its queue is empty and the scan
is back at its start. A sweep that expires many sources takes more passes, because each
expiry is written under its namespace's source lease inside the scan's 15 seconds. So a
source's entry is queued within the bound plus one sweep.

The copies are served until the queue reaches the entry. A pass reads one page of 40
entries and starts no source after three quarters of its 60 seconds, so when many
sources expire together (a lowered setting, a fleet parked past the bound) their copies
are retired at most 40 sources a pass, a sync interval apart. Until the queue reaches an
entry its source's copies are still served, and until the entry is cleared no turn of
the source is claimed.

The bound has to stay above the longest time between two turns of a healthy source. A
listed container that is not asked only for what changed (`selection: listed`,
`changed_since: false`) has one turn per
`LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS`
([when a source is due](#a-worker-subjects-turn)), and only a turn's last commit without
an error renews `verified_at`. At a bound equal to that interval the source is past the
bound from the moment its next turn is due until its worker claims it, and a sweep in
that window expires it. Under that interval it expires between every two turns, and an
expiry does not move the time the next turn is due, so the source holds no copy until
that turn imports everything again. So the setting stays above the full interval plus a
turn's bound (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`) and one sweep.

The two bounds and the full interval are live settings, and a change of one answers what
it means for the sources already there. The change is stored and audited first, whatever
the warning: a warning never refuses a value, and the answer carries the value before
and where it came from, so the change can be taken back
([override a live setting](../operations/runtime-settings.md#override-a-live-setting)).

| Changed setting   | Warning                    | When                                                                                                                                                             |
| ----------------- | -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Either bound      | `bound_shorter_than_turns` | An active assigned source of any org has a stored gap above the new value. It names 20 such sources (org, namespace, name, gap) and counts the others in `more`. |
| The full interval | `interval_reaches_bound`   | The new value is at or above the smaller bound: a container listed whole has one turn per full interval. No source is read.                                      |
| Any of the three  | `advice_unavailable`       | The sources could not be read. The change is stored.                                                                                                             |

One statement finds the sources: the registry's active assignments select their state
rows by the state table's sorting key, and the statement returns those whose stored gap
is above the value, with their count, in the order of org, namespace and name. A source
with fewer than two verified turns has no stored gap and is not named: the list's
`outside_bound` judges it by its schedule. Source names of every org are answered only to
a platform administrator, by the settings route and by `loom settings`, which holds the
deployment's stores. A cell action's answer leaves the cell, so `cell.settings_set`
answers the warning with no source named and all of them counted in `more`.

Lowering the copy age bound expires, on the next sweep, every source not verified within
the new value.

Each pass counts six things, which name no org, namespace or source. Three count
sources:

| Count             | Sources                                                                                                               |
| ----------------- | --------------------------------------------------------------------------------------------------------------------- |
| `expired_silent`  | Expired by this pass while `ok`, `importing` or `failed`: their worker stopped.                                       |
| `expired_waiting` | Expired by this pass while `needs_reconnect`, `blocked`, `revoked`, `upstream_disabled` or paused: a person must act. |
| `silent_over_day` | Silent: still inside the bound, not paused, `ok` or `importing`, and not verified for more than a day.                |

"Silent" has one definition, `silent` in
`server/knowledge/domain/source_worker_schedule.py`, which the pass and the source list
both call. Each count is what one pass saw: one page of the scan, 1,000 sources or 15
seconds, so on a deployment with more assigned sources than a page a single pass is not
a total.

The other three count what the pass's runs of a narrowed source's split left, or what the
note of a run that left only decisions held for a person says it left
([narrowing a source](decision-lineage.md#narrowing-a-source)): `narrowed_for_a_person`,
kept decisions left for a person, which stay readable to the whole collection;
`narrowed_unasked`, other sources' documents left unasked to be mined again; and
`narrowed_unrecorded`, kept decisions left waiting on a row of the mirror no record
states, which also stay readable to the whole collection until a run splits them, and
which no answer names, since which decisions wait turns on the mirror's rows.

The worker's pass is private, so its `loom.worker_status` row holds a code and no
duration, outcome or error text. The counts are the exception: the pass declares
them (`pass_context.public_counts`), and the supervisor writes the keys
`PUBLIC_COUNTS` names for the worker into the row's `detail`, on every pass, a failed
one and a pass that counted nothing included. A count of 0 therefore says that a pass
ran. Once it leaves its private scope, the pass also writes them to one log line, all
but `narrowed_for_a_person` and `narrowed_unrecorded`: rows of the mirror decide those
two (a decision left `refused` is counted for a person), and a log carries codes only of
what a mirror holds. The line is written when any count it carries is above zero.

The scan also counts the mirrored sources of its page, not paused, that hold a copy whose
access list is past the source's bound (one read of the namespace's mirror and one count,
per namespace with such a source), and once the pass leaves its private scope it adds
them to the counter `loom.knowledge.access.stale_sources`, which the
`LoomAccessListStale` alert reads ([access lists](access-lists.md)).

They are read from the stored rows, so every replica answers the same and a restart
loses nothing:

- `GET /v1/admin/workers.status` (a platform administrator) carries, on the
  `knowledge_source_retire` entry, `counts` (the newest stored pass) and `counts_28d`:
  `silent_over_day_max`, the largest `silent_over_day` of one pass in 28 days;
  `expired_silent` and `expired_waiting`, summed over them; `passes`, how many passes
  carry counts; `days`, the window; and `first_pass_at`, the start of the oldest of
  them. A pass of a build that records no counts is not in `passes`, so `first_pass_at`
  and `passes` say how much of the window the reading covers. Either key is absent
  while no stored pass carries a count.
- `loom workers status --worker knowledge_source_retire` prints both, the narrowing
  counts of `counts` when they are above zero (`narrowed_for_a_person` and
  `narrowed_unasked` on one line, `narrowed_unrecorded` on a line of its own): most
  deployments never narrow a source.
- The dashboard's Health page shows the same on the worker's row.

The counts span every org, so no operation, health answer or in-process status a tenant
reads carries them. A namespace's readers get their own namespace's numbers from
`knowledge.source.list`: `copy_counts.silent_sources` (the assigned sources whose
`sync.silent` is true) and `copy_counts.expired_sources_week` (those whose
`sync.copies_expired_at` is within the last seven days), counted over the sources the
list shows, beside `copy_counts.withheld_sources`. The pass writes `copies_expired_at` and
clears `last_full_at` only where the source holds a copy, so both go only where the list
shows the source's turn counts: never for a mirrored assignment, and for a namespace
assignment only to a caller whose labels hide no document of the namespace.

### What differs from a source read through the operator's worker

An assigned source's copies are read by every reader of its namespace on the strength of
the worker subject's reads, within the two time bounds
([where an assigned source lives](#where-an-assigned-source-lives),
[copies of a connection nobody verified](#copies-of-a-connection-nobody-verified)). A
source that is revoked or that nobody verifies loses its copies
([a worker subject's turn](#a-worker-subjects-turn),
[copies of a connection nobody verified](#copies-of-a-connection-nobody-verified)). An
assigned source syncs under either storage authority
([a worker subject's turn](#a-worker-subjects-turn)).

A source read through the operator's source worker keeps owner-only copies, served on
evidence of the owner's own access, and is refreshed only under the Postgres knowledge
authority; its requirements, with the test that shows each, are in
[requirements and their tests](mcp-source-worker-boundary.md#requirements-and-their-tests).

### Many sources in one org

Three bounds decide how an org with thousands of assigned sources behaves:

- **A first import is paced by the org's write bucket.** A turn of a source that lists D
  documents on one page sends D `put`s and two `commit`s, so N sources send N × (D + 2)
  requests of `source.worker.write`: 200 at once and 20 a second for the org at the
  defaults, however many workers send them. A turn's polls, one `claim` and one `stored`
  for each listing page of up to 500 documents, and in the turn that ends a full
  listing of a `listed` source one more for each 500 copies it holds, and a `renew`
  every 3 to 4 seconds while the reader holds a page, draw
  `source.worker.poll`: 200 at once and 40 a second. A
  fleet that is the org's only active trust domain and sends under those rates is never
  refused by the org; beside other active domains it sends under its equal part of them
  (below). Every read of an
  agent's `claim` names its caller's home namespace; it still reads the whole index
  granule those rows are in, which the org's other sources share. The `claim` of a
  subject that is no agent's reads the org's registry rows once and draws a slot of
  the caller's own where the namespace tier would be.
- **Sources that expire together are retired a page of the queue a pass.** The scan
  queues what it reaches in its 15 seconds, each expiry under its namespace's source
  lease, and the queue then retires 40 entries. An entry queued behind the queue's
  position is read by the next sweep, and an entry is cleared only by a pass that finds
  it old enough. So N sources take at least N / 40 passes, a sync interval apart, until
  no copy is served, more when a pass's seconds end before its 40 entries (9 for the
  200 below). Passes that run back to back, as the test's do, take N / 40 more to clear
  the entries (5 below). Passes a sync interval apart at the defaults clear an entry as
  they retire its copies, as stated under the table.
- **A deep source is retired inside its removal.** The request retires pages of 500
  copies for up to 20 seconds, and the worker's pass takes what is left.

`tests/integration/test_document_worker_load.py` measures the three. Its first test runs
80 sources of 5 documents by default, two pages of the retirement queue. The table is
from runs with ClickHouse held to two cores, one server process and the fake embedder:
its first five rows from one run of the first test with 200 sources
(`LOOM_LOAD_SOURCES=200 pytest tests/integration/test_document_worker_load.py -q -s`),
and its last two rows with `LOOM_LOAD_LEG=deep`. The wall-clock numbers are upper
bounds: the machine ran other work. Rows, bytes and memory are each the largest over the
statements, from `system.query_log`.

| Run                                      | Result                                                                                               |
| ---------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| 200 sources of 5 documents, first import | 393 s, no request refused                                                                            |
| The same sources, all expired at once    | 9 passes until no copy is live, 5 more to clear the entries; the longest pass 42 s of its 60         |
| The same sources, imported again         | 311 s, no request refused, every document uploaded again                                             |
| A `claim`'s reads                        | 432 rows, 93,807 bytes, 4.8 MB of memory (34 rows with 8 sources)                                    |
| A retirement pass's two discovery reads  | 1,112 rows, 184,662 bytes, 5.2 MB of memory                                                          |
| `remove` of a source of 5,000 copies     | 3.3 s in the request, ten pages of 0.23 to 0.31 s each; no copy live when it answers, no pass needed |
| Expiry of a source of 2,000 copies       | one pass of 2.2 s, four pages of 0.26 to 0.34 s each                                                 |

For a larger org an operator raises the org's limits of the two rate classes, not a
setting: `POST /v1/admin/ratelimit.set` with `{org, op_class, capacity, rate}` for
`source.worker.write`, and for `source.worker.poll` when a `claim`, `stored` or `renew`
is refused. The limits hold for every worker of the org together; another org draws its
own. Nothing is raised for the expiry drain: its pace is at most 40 entries a sync interval
(`knowledge_source_sync_interval_seconds`): at least 31 hours for 5,000 sources at the
defaults until no copy is served. At the defaults a sync interval (900 s) is longer than
the age that clears an entry (660 s), so the pass that retires the copies of an entry an
earlier pass queued also clears it. An entry the queue reaches in the pass that queued
it is read a second time, by the next sweep.

**One trust's fleet cannot take another's part of the org's limits.** The agents of one
workload trust (`sa:<trust>:<agent>`) are one trust domain. For each of the two worker
classes the org's limit is divided, in equal parts, among the trust domains of the org
that made an attempt in that class in the last minute, admitted or refused, and an
agent's call must also pass its domain's bucket (`server/core/ratelimit.py`,
`GROUP_CLASSES`). The bucket is drawn and given back with the org's, from the verified
token. One active domain has the whole limit and is admitted as the org bucket alone
admits it; a domain silent in a class for a minute is no longer counted there, and is
counted again at its next attempt, before that attempt is judged. The split is not
weighted by sources or agents, and it has no setting and no override: an operator still
raises the org's limit, which every share follows at its next check. A worker subject
that is no agent's draws no share. Calls in the carved-out `bench` traffic class are
counted apart, as their buckets are apart: a benchmark's domains divide the `bench`
limit and take no part of the limit production draws.

Each process counts the domains whose requests it served, in its own memory: the count
is derived from traffic, is never the authority for anything else, and starts again
after a restart. With one web worker a replica that is every domain the replica serves,
and each replica divides its own part of the org's limit. With several web workers on
one bucket table (`LOOM_RATELIMIT_SHARED`), a process that serves none of a domain's
connections does not count that domain, and the other domains draw a larger share
through it: the late domain's rate then lies between its share and what the org's bucket
alone would leave it, and the org's bucket still bounds the sum.

In the same test file, `test_a_late_trust_domain_gets_its_share_at_ci_size` imports 2
sources of one trust domain, 10 documents each, alone and then beside 18 sources of
another domain that start first, with the org's write limit a hundredth of the default
and the workers on a simulated clock, where each op costs 0.25 seconds, so the run is
the same on every machine. The late domain starts when a write is first refused. The
test fails when it takes three times its time alone or more:

| Run                                           | The late domain's 2 sources end after | Against alone |
| --------------------------------------------- | ------------------------------------- | ------------- |
| Alone                                         | 958 simulated seconds                 | 1             |
| Beside 18 busy sources                        | 1,032 simulated seconds               | 1.08          |
| Beside 18 busy sources, the org's bucket only | 13,732 simulated seconds              | 14.33         |

The last row is the same run with `GROUP_CLASSES` empty, so that no trust-domain bucket
is drawn. In each run one of the two sources has a turn whose last commit is refused and
waits out that turn's bound of 600 seconds, which is most of the time alone.

**A sync write reads its own source's copies, not the namespace.** A worker's `put` and
the sync worker's write of an item it fetched store the document as `knowledge.upsert`
does, without its two duplicate hints: those read the document hashes and the chunk
hashes of the whole namespace, and no caller reads a sync write's answer. A caller's
`knowledge.upsert` still runs both. In the same test file,
`test_a_puts_read_rows_do_not_grow_with_the_namespace` uploads 40 documents of one source
beside the documents another writer holds in its namespace and sums each upload's reads
from `system.query_log`. The most one upload read:

| Other writer's documents | Rows read by statements over `loom.documents` alone | Rows read by every statement |
| ------------------------ | --------------------------------------------------- | ---------------------------- |
| 2,000                    | 284                                                 | 3,489                        |
| 10,000                   | 457                                                 | 5,728                        |

The second row is `LOOM_LOAD_OTHERS=10000` on that test. The first figure sums the
statements whose only table is `loom.documents`; a statement that also reads
`loom.chunks`, such as the read of the copy at the upload's address, counts in the
second figure alone. The test fails when the first figure is above the source's copies
plus 1,000. It does not bound the second: an upload's two point reads of `loom.chunks`
each read one index granule of a merged part, the chunks of its neighbours in the sort
order included, so those rows follow the granule and not what the namespace holds.

The run embeds with the fake embedder, so it does not cover embedding latency or an
embedding budget that refuses (`over_budget`). Two legs of the test run on request and
state no number here: `LOOM_LOAD_LEG=saturation` (50 sources of 200 documents against an
org write bucket a hundredth of the default, beside five sources that start once the
bucket is empty) and `LOOM_LOAD_SOURCES=5000 LOOM_LOAD_DOCUMENTS=2` on the first test.

### The org-wide list

`knowledge.source.list_org` answers an org admin every source of the org, a page at a time
([every source's health](../features/knowledge.md#every-sources-health)). It skips
the per-namespace gate, so its one guard is `authz.org_reach`: a token of org `*` or of
another org, a token with per-namespace roles and a delegated token are refused whatever
their flat roles. The rows it may show are those of the caller's org-wide scope
(`context.resolve_org_scope`): a restricted namespace only with a grant on it, and never a
mirror. A synced page adds that scope's terms to the registry read, which keeps the org's
active rows outside the reserved and inactive namespaces, after the last page's
`(namespace, name)`, in that order. A live page keeps the org's leg states
(`broker.leg_states`) of the registrations that stand (`registrations.rows`), read beside
the scope check, whose namespace the scope admits and is active. A source removed, or
removed and added again under its name, keeps its old id's legs in the audit; its row shows
only the standing registration's, as the namespace's `live.source.list` shows them and the
broker keys its breaker. Both apply the scope on every page, so a cursor carries a position
and no grant.

The cursor is the last row's `(namespace, name)` under the server's MAC, bound to the op,
the org, `rows` and, when the call filters, its sorted `states` and `kinds`
(`encode_bound_key`): one minted for another org, the other table or other filters answers
`VALIDATION_ERROR`. An unfiltered call keeps the binding without filters, so a cursor of a
build that filters nothing reads back on one that does, and the reverse. A filtered cursor
reads back only on a build that filters: during a rolling upgrade, the `next` of a
filtered page answers `VALIDATION_ERROR` when it reaches a replica of the build before,
which drops the filters into `ignored_args` and binds without them, until the rollout
ends; a retry or a new first page reads on. A synced page reads the sync states and the
budgets of its own rows once each, with its admin checks, decodes each stored state once,
and judges each row's state and bound from it by the rule a read's coverage and the
catalogue card use (`sync_health.health_of_details`); its sync block is
`domain.sync_shown_state` of the same state. A row of a namespace the caller administers
also shows its budget, as `knowledge.source.list` shows it to that admin: its rate
(`sync_health.rate_view`, so every surface names the same pause instant), and a `paused`
state while that pause runs, which coverage and the card do not read. Each row's
`last_success_age_s` runs from `sync_health.last_success`, the earlier of its last sync
and its last ok turn (a worker's source: its last verified turn), or from its
registration, so a failing source keeps ageing against its bound; its `probe` is the
stored record as `source_probe_state.record_of` reads it, shown only for a source shown to
every reader of its namespace. A failed budget read answers null rates, with a `degraded`
note when a row of the page would have shown one; a failed totals read answers null
totals, with a note, since the rows need nothing from it; a failed read of the leg states
or the registrations answers no live rows, with a note. A failed state read fails the
call.

`kinds` filters in the registry read, on the kind rows show (`mcp` for any worker marker).
`states` filters after the judgement, since a state needs the row's sync state and budget:
a filtered call reads registry pages of `page_size` rows, at most two
(`source_health.SCAN_PAGES`, not a setting), keeps the rows in the states asked for, and
stops when its page is full, cutting `next` after the last row it read. A rare state costs
the caller more pages, never a longer call: a filtered first page makes at most six keyed
reads and the totals' one, against three and one unfiltered. The totals
(`store.org_sources_totals`) are one count over the registry under the same scope fragment
as the rows: the active sources, and the served ones whose stored status is not a pass
(`PASSED_STATUSES`), read from the sync state table, or from the cursor table under the
Postgres authority. They ignore the filters and come only with the first synced page.

`knowledge.source.list` judges each source shown to every reader of its namespace
(`domain.served`: not a mirrored, connected, crawl or worker's source) by the same rule,
from the states and pauses it already reads, and adds `health`, `last_success_age_s` and
`lag_bound_s` to its sync block, so a namespace admin's tab shows what the org-wide list
shows for it.

## Items and links

A source's items are its things to read, of mixed types:

| Kind     | Item `type`                              | Fields                                                                                        | Reads                                                                                                                                  |
| -------- | ---------------------------------------- | --------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `gdrive` | `folder`                                 | `id`, `recursive` (default `false`)                                                           | the folder's files; with `recursive`, every subfolder's too, to a depth of 8 and at most 500 subfolders per source (both not settings) |
| `gdrive` | `file`                                   | `id`                                                                                          | one file of a kind `include` names                                                                                                     |
| `gdrive` | `shared_drive`                           | `id`                                                                                          | every file of a shared drive                                                                                                           |
| `gdrive` | `filter`                                 | any of `name_contains`, `kinds`, `modified_after` (a date), and optionally `in` (a folder id) | the files that match, as a query the server builds                                                                                     |
| `notion` | `page`, `database`                       | `id`                                                                                          | as today's `page_ids` and `database_ids`                                                                                               |
| `notion` | `workspace`                              | none                                                                                          | every page and data-source row shared with the integration ([workspace](#a-page-stores-workspace))                                     |
| `notion` | `exclude_data_source`, `exclude_creator` | `id`                                                                                          | beside a `workspace` item: a data source's rows, or the pages a person or integration created, kept out                                |
| `linear` | `project`                                | `id` or `slug_id`                                                                             | the project's documents, as today's `project_ids`                                                                                      |
| `linear` | `team`                                   | `id` or `key`, optionally `include`                                                           | the team's issues and the data sets `include` names ([tracker teams](#tracker-teams-and-workspaces))                                   |
| `linear` | `workspace`                              | optionally `include`                                                                          | every team the credential sees, as a `team` item reads one                                                                             |

Every id keeps today's alphabet check, since an id goes into a store query or a request
path. A `filter` never takes a raw query string: each field has a pattern (a name
fragment of printable characters, an ISO date, `kinds` from the `include` table), quotes
and backslashes are escaped, and `server/clients/gdrive.py` builds the query, so a
caller cannot widen a listing past what the fields say. `include` stays the source-wide
file-kind filter.

A source holds at most 300 items (a wire contract, not a setting; a `linear` or `notion`
source keeps its 20 until its turn bounds what it lists, and a `linear` source holds
at most 100 teams or the one workspace), and at most
`LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS` documents (default 500,000, with no upper bound).
The bound counts the source's stored documents plus the new ones a turn writes. A turn
over it (a listing grown past it, an item swap whose new files are listed before the old
copies retire, or a lowered setting) holds back new documents only: it finishes its
listing, rewrites changed lists, retires, and lands its listing row, so its copies drain
back under the bound and no list goes stale; `inspect` and `loom doctor` show
`too_many_documents` meanwhile, with the count, for a `namespace` source; for a mirrored
source, its connected owner sees the code without the count.

A sync turn's reads of a source's stored copies are linear in their number: a full
listing reads them once, in address ranges, and an incremental turn reads the copies at
the addresses it lists, and the chunk granules those addresses fall in. A page of the full read (`store.sources._revisions`, 50,000
addresses) is three statements: the page's addresses, read in key order without `FINAL`,
so it stops at the page's end; the copies of the closed range up to the last of them,
under `FINAL`; and the live chunk keys of the same range, whose read of
`loom.chunk_supersessions` is narrowed to the range too. A full folder listing also
checks each copy's text for pictures, so it reads the page's copies in ranges of 10,000
addresses, and no statement holds more text than that. The tag is not part of the sort
key, so a page also reads the rows of the namespace's other sources between its
addresses. The turn keeps that read (`TurnResult.copies`), so absence is found in it,
with no second read; an address the turn wrote, or retired as an item's old one, was
read before the write and is left alone. A new item of an incremental turn takes its
room from one count of the source's documents. An incremental turn of a folder or
`recording` source reads the copies at its listed addresses alone
(`store.sources.revisions_at`, the addresses sent as an external table), so a file that
moved is written at its new address as a new file, and the next full listing retires its
old copy, fetching the file once more when the old address sorts after the new one. The
other kinds read every copy each turn: a `linear` turn of projects lists every document
and retires on every complete listing, a `notion` turn reads its copies before it lists, and a
mirrored, crawled or Slack turn reads every copy's list or day. The reads and the count
are decision statements: they decide what is absent, the room left and what is
unchanged. Each turn's statements carry `worker.<worker>.turn st_<id> <call tag>` as
their `log_comment`, whose id and call tag are the `request_id` and `call_tag` of the
turn's ledger row that names the source, so `system.query_log` gives the rows a turn read,
per source; its start's carry
`worker.<worker>:<source id>`, or `worker.<worker>` alone in a turn the request worker
starts, whose marker names no source id. A mirrored turn's carry none: it runs as
private work, which sends each of its statements with an empty `log_comment`.

A turn whose read holds an item's copy under another address (a full listing's copy of
the same file id) writes the item at its new address and retires the old copy once the
write lands. Before the fetch, the new address takes a `moved` alias of the old address
and of each address the old one had moved from (`item_links_write.record_move`), so a
link that names any earlier address still reaches the item after the old copy is
retired. A failed alias write fails the turn, so the next pass meets the move again;
before every replica runs the link writers no alias is written
([links](links.md#profiles-and-trust)).

A source assigned to a worker holds at most 200,000 documents whatever the setting
(`MAX_ASSIGNED_DOCUMENTS`): each page of `knowledge.source.worker.stored` reads its
copies to the end of its addresses, and each new document's upload counts them, so its
reads grow with the square of its copies. An override of the setting above 200,000
waits for every live process to run the build that reads it (`setting_gates.FLEET_GATED`,
`machines.fleet_at` of `281_source_max_documents_gate.sql`): until then `settings.set`
answers 409 `PRECONDITION_FAILED`, `reason: "fleet_not_ready"`, and stores nothing. The
default and the variable are not gated: each process holds a source to its own value, so
during the rollout an older process holds back a source's new documents past its own
default, 50,000, while a newer one takes the new default at once. A repository's
documents read a bound above 200,000 as 50,000 until the rollout ends
([repositories](../features/code-index/repositories.md)). An older process refuses to
start with the variable above 200,000, so set `LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS` that
high only after the rollout, and before rolling back past this build set the override
back to 200,000 or less, which an older build reads.

A retention preview reads at most 200,000 of a source's documents in scope past the
cut-off (`source_governance.PLAN_ROWS`), and only counts those with no item time:
`knowledge.source.set_retention` on a source with more answers 422 `SCOPE_TOO_LARGE` and
changes nothing, so such a source sets a longer retention first and shortens it in steps
([source governance](source-governance.md#preview-confirm-and-the-pending-hour)).

A listing asks the store about at most 50 parent folders per query (not a setting), so a
source of many folders lists in several queries; a recursive folder's subfolders are
walked on every listing, so a new file in a new subfolder arrives with the next turn,
and files moved in with it (a move keeps a file's change time) with the next full
listing; a walk the pass deadline cuts leaves the listing incomplete, so the turn keeps
its stamp. A walk cut at its depth or folder bound still lets a full turn retire a file
the store reports deleted or trashed, or one of a kind `include` no longer names, but
never one the listing merely lacks, since it may sit below the cut.

A probe checks a bounded sample: every item while there are at most 20, otherwise the 20
items added last, and the answer says `sampled: true` with the number checked, which is
shown wherever the item count is.

On a mirrored source, the probe and the status hold back what depends on what a person
can read:

- A mirrored source's probe answers reachability, the number of items checked and codes,
  never a count, a sample of titles or a summary that names a file, since it lists as
  the owner or as crawled people; which items were checked goes only to a connected
  source's owner. Of a connected Drive source's audio and video, its add's dry run and
  its owner's check answer only the transcription `route` and the kinds no file of which
  is transcribed (`untranscribed`), when some of its media is not transcribed (a kind is
  named, or the route is `none` or `unpriced`) or the daily quota is 0, which transcribes
  none of them, with nothing counted
  ([transcribed audio and video](../features/knowledge.md#transcribed-audio-and-video)).
- To anyone else, a mirrored source's probe, status and `sync_now` answer only
  source-level codes, whether the credential and its scopes work and `owner_inactive`,
  and depend only on source-level conditions, so a held-back code reads as a clean sync.
  `rate_limited`, which grows with how much a source lists, an item refusal, a per-file
  or per-item code (`item <n>: http_404`, `too_large`,
  `extraction_failed:<code>`), the oldest listing start and every last-sync time go only
  to the owner.
- A refused item of the sample refuses `add` or `update` only on a `namespace` source
  and on a connected source probed by its owner; on any other mirrored probe items never
  refuse, and only the source-level codes do. The next
  sync turn reports a refused item as `item <n>: http_404`, to those who see per-item
  codes, and goes on with the rest.

### The link parser

`server/knowledge/domain/source_links.py` turns a pasted link into an item, with no
request to the store:

| Link                                                                                                                                     | Item                                                              |
| ---------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| `https://drive.google.com/drive/folders/<id>`, with or without `u/<n>/` or `mobile/`                                                     | `gdrive` `folder`                                                 |
| `https://drive.google.com/file/d/<id>/…`                                                                                                 | `gdrive` `file`                                                   |
| `https://docs.google.com/document/d/<id>/…`, `…/presentation/d/<id>/…`                                                                   | `gdrive` `file`                                                   |
| `https://www.notion.so/<slug>-<32 hex>`, `https://www.notion.so/<workspace>/<32 hex>`, `https://<workspace>.notion.site/<slug>-<32 hex>` | `notion` `page` (`database` with `?v=`, unless `p=` names a page) |
| `https://linear.app/<workspace>/project/<slug>-<id>`                                                                                     | `linear` `project`                                                |

A shared drive's own link has the folder form: a folder link names a folder, read
without its subfolders, even when it is a shared drive's root; a recursive folder at a
drive's root is turned into a `shared_drive` item by the probe. A link of another host,
with no id, or to something the sync does not read (a spreadsheet, a single issue)
answers `unreadable` with the reason, as does an `open?id=` link, which names a folder
or a file alike. The parser takes a list and answers each link, so a paste of fifty
links shows which three it could not read. It is `knowledge.source.parse_links` (viewer;
no store request, nothing written), which agents use to preview pasted links; `add` and
`update` take links directly. A page link that turns out to be a database is reported by
the probe. A project link carries the project's short id, which `add` and `update`
resolve to the UUID the store's API takes, in one lookup before the probe.

### Wire shape

`knowledge.source.add` takes `items`, or `links` it parses (an unreadable link refuses the
call naming the first 10 with their reasons and counting the rest, `BAD_LINK`), and still
takes `config`, which it turns into items (`folder_ids` into `folder` items, and so on),
so an N-1 client keeps working. `list` and `inspect` answer `items`, and `config` in
today's form when the items can be written in it, else `{}`; a mirrored source answers
`config` `{}` to everyone. A filter has no owner field: it would keep a person's address
in the registry, which outlives their erasure. Its `name_contains` is an admin's text and,
like the source's name, stays in the registry and the audit log after an erasure.

`knowledge.source.update` takes `add_items`, `remove_items` (each also as links) and a new
`include`, probes what it adds with the stored credential (the same sample rule), and
writes the source at its next version under the namespace's source lease. Its audit row
names the namespace and the name; a shared source's also names the items added and removed
and the new `include`, and a crawl's counts the items beside its delegation proof. `add`'s
row names a shared source's items, none of a connected source's, and for a crawl only its
delegation proof, with the `subjects` as keyed hashes. Removing every item is refused
(`BAD_CONFIG`); `remove` ends a source. Changing `access` is a new source. For a `crawl`,
`update` also takes `crawl_options` (its new `subjects` and `directory_subject`). A crawl
update proves the operator before it compares the change and probes the delegation and the
directory instead of the items. Every `update` and `rotate` of a crawl needs the same
roles as `add`, since its credential reads every listed person's drive: a namespace admin
without an org-wide role cannot change whose drives it reads, what it reads of them
(items, `include`) or the key it reads with.

### One document, one owner

In a namespace, one document per address, as today, owned by one source: the source
whose `source:<name>` tag it carries, written by the sync worker (today's ownership
check). Only the owner rewrites the document when its file changes and retires it on
positive evidence (today's retirement rule), and a document another writer (a person, an
agent) wrote is never overwritten or retired by any source, as today. A mirrored
document also carries `source-id:<id>`, the id of the source that wrote it, and in a
mirror that tag, not the name, decides ownership: a later source of the same name owns
none of an earlier one's documents, and the cleanup of a stopped mirrored source retires
by it. Only N writes a mirror, so every mirror document carries the tag. Inside a mirror
a document's `source_uri` is its address with the source id appended
(`<address>#<source id>`; the address is the part before the last `#`, and citations and
answers use it), so each mirrored source writes its own copy with its own list under the
table's key, heads and document machinery as they are, and no source's write or
retirement touches another's copy. The legs answer the address itself, dropping
duplicates after the check ([below](#the-mirror)), and a `get` or `download` of an
address answers the namespace copy when the reader may see it, else the newest mirror
copy the reader may see. Only the owning source's turn writes a mirror document's list;
any other writer of a mirror row (a retention or tier move, a sweep, a reindex) writes a
tombstone or `unread`, never a list it carried. Only those writers and the erasure write
rows under a mirror's name; no request does. How a stopped source's documents and rows
are found and cleaned when several sources, builds or names meet is the implementing
pull request's to specify.

In a namespace, a second source that lists a file at an address where a document is
counts it `skipped`, as today, and fetches no content. No source reads whether another
is live: an address is free exactly when no document is there. Once the owner's document
is retired or removed (by the [retirement rule](../features/knowledge.md#document-sources),
or its `remove` with `delete_documents`), the next source that lists the file writes it as a
new file under its own tag at its next full listing
(`knowledge_source_sync_full_interval_seconds`). A kept document (one a `remove` without
`delete_documents` left) is skipped by every source until `knowledge.delete` removes it,
as today.

So a file that two `namespace` sources reach is written once and read through one
document. Between the owner's retirement and the other source's next listing of the
file, the document is missing; that gap is the cost of keeping one owner per address
there. A mirror stores duplicate chunks for a file two mirrored sources reach instead,
and a later copy reuses the vectors an earlier copy of the same file already stored
([vector cost](failure-and-recovery.md#vector-cost)), except a Drive copy: a Drive source
is rolling and reuses no stored vector, and derives each copy again before its window
ends ([rolling sources](source-governance.md#rolling-sources)).

A mirrored predecessor never makes `add` of its name answer `SOURCE_DELETE_PENDING`,
since mirror ownership goes by source id, and it counts toward no source quota while it
waits; its pending retirement shows to no caller. `remove` with
`delete_documents` removes the source's documents for good, and without it they stay as
kept documents, which `add` of the same name refuses to take over
(`SOURCE_DOCUMENTS_KEPT`), unless the source was rolling: its removal purges them, and
`add` answers `SOURCE_DELETE_PENDING` until the purge is done. A mirrored source's documents
always go: retired, or removed for good from the mirror with `delete_documents`
([below](#the-mirror)).

## Credentials

A source has a `credential_mode`:

| Mode        | Credential                                                                                                 | Registers it                                                                        | Writes to                                            |
| ----------- | ---------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- | ---------------------------------------------------- |
| `shared`    | Today's: a service-account key, an integration token, an API key                                           | an `admin` of the namespace                                                         | the namespace, or its mirror when `access: mirrored` |
| `connected` | The registering person's own connected account for the kind's store                                        | a person named as `writer` or `admin` on the namespace itself; the source is theirs | that namespace's mirror                              |
| `crawl`     | A service account with domain-wide delegation that reads, as each listed person, what that person can read | an `admin` of the namespace who is also an org admin of the org                     | the namespace's mirror                               |

The gate of `add`, `update`, `check`, `sync_now` and `remove` drops from `admin` to
`writer`. The handler then requires `admin` for a `shared` source, and for a `crawl`
source `admin` of the namespace who is also an org admin of the org on every one of
those ops. A `connected` source's owner is named as `writer` or `admin` on the namespace itself: a
grant held through a group, or on a collection above the place, admits the person at the
gate but is not the owner's standing, which is read from the grants of the place under
the person's own spellings. Without it `add` answers `CONNECTION_UNAVAILABLE`, and a
source whose owner loses it stops. A connected source's `add`, `check` and `update` run as
[private work](live-broker.md#private-work) (`fail_closed.private_answer`), and one that
refuses because the caller's grant on the namespace could not be read counts as the
server's failure in the request's ledger row. On a `connected` source only its owner adds items or changes `include`, since
the items read with the owner's account; its owner or an admin of the namespace may
`check`, `sync_now` and `remove` it, and only its owner, who sees them, removes its
items. `rotate` stays `admin` (for a crawl, also the org-wide role) and is refused for a
`connected` source, whose credential is its owner's connection. Owners are compared as
canonical subjects (`server/auth/aliases.py` `canonical_subject`), so a person's other
spellings are the same owner.

`LOOM_KNOWLEDGE_SOURCES_MAX_PER_NAMESPACE` (default 8) bounds a namespace's `shared` and
`crawl` sources, as today. `LOOM_KNOWLEDGE_CONNECTED_SOURCES_MAX_PER_PERSON` (default 8)
bounds a person's `connected` sources in one namespace, and
`LOOM_KNOWLEDGE_CONNECTED_SOURCES_MAX_PER_NAMESPACE` (default 64) all of a namespace's,
so writers cannot fill an admin's quota or the sync's passes. A crawl's credential reads
every listed person's drive, which is why it needs an org-wide role; a turn stops a
crawl whose registrant no longer holds `admin` on the namespace and an org-wide role, as
the owner check below stops a connected source.

### Connected accounts

A person connects their own account from the dashboard (Settings → Connected accounts)
or with `loom connect gdrive|notion|linear`. Connecting needs `LOOM_PUBLIC_BASE_URL`:
the redirect URI registered with the store is built from it, never from a request's
`Host`.

- The flow is bound to the browser that starts it, as SSO account linking binds its
  ticket (`_link_cookie` in `server/auth/oauth.py`). The dashboard's page calls
  `POST /v1/connect/<kind>/start` with its bearer token, which must be the person's own
  first-party sign-in session (`sid` and `fps`: the dashboard's sign-in, with a password or
  single sign-on, or `loom login`), which a minted or service account's token lacks
  (`reason: sign_in_session_required`); the cookie below, not the token,
  is what ties the connection to one browser. The server keeps a single-use `state` in
  Keeper for 10 minutes, bound to the subject and to a random binding it sets in that
  browser as an HttpOnly, `SameSite=Lax` cookie, and answers the store's consent URL,
  which the page opens. The store redirects to `GET /v1/connect/<kind>/callback`, which
  stores the connection only when the request carries the cookie whose binding the
  `state` names; the subject is the one recorded at start. A consent URL sent to someone
  else attaches nothing: their browser has no such cookie. `loom connect` opens the
  dashboard's Connected accounts page for the kind, where the person signs in if they
  have not. PKCE where the store takes it; `include_granted_scopes=false`, so an earlier
  grant of the same client is not folded in.
  After consent succeeds, a callback whose HTTP `Accept` header prefers HTML returns
  a redirect to the fixed same-origin `/settings/connected-accounts` path. Other clients
  receive `{"connected": true}` as JSON. Both responses disable caching, carry
  `Referrer-Policy: no-referrer`, vary on `Accept`, and clear the browser binding cookie.
  The dashboard URL carries no code, state, token or caller-supplied return address.
  When the provider refuses the consent (an `error` in its redirect), the callback spends
  the `state`, exchanges nothing and stores nothing. It keeps the refusal as a reason a
  person reads (`provider_refusal` in `server/knowledge/domain/connected_accounts.py`):
  the `error` when it is a code of RFC 6749 section 4.1.2.1 or OpenID Connect Core
  section 3.1.2.6, else `other`, and the `error_description` on one line, every Unicode
  category C or Z character (control, format, surrogate, private-use, unassigned,
  separator) a space, cut to 200 characters, and dropped when it repeats the callback's
  state, code or browser binding. An `error_uri` is not kept. A browser is redirected to
  `/settings/connected-accounts?kind=<kind>` with the reason in a cookie of that path
  (`loom_connection_refusal`: two minutes, `SameSite=Lax`, `Secure` under an HTTPS
  redirect URI, readable by the page), which the page's list reads, clears once mounted,
  and shows on the provider's row as text. The reason never rides the page's address, so
  a link cannot put text on the page, and no access log or referrer carries it. Another
  client is answered 422 `CONNECTION_UNAVAILABLE` with `reason: provider_refused`,
  `provider_error` and `provider_error_description`. The reason is not kept on the
  connection row: `loom.connected_accounts` has no column for it, and a provider's
  description can name the account's address, which the row seals, so keeping it would
  take a sealed column under `loom secrets reseal` and in the disconnect's residue check
  for a notice.
- Scopes, the narrowest each store has:
  - `gdrive`: `https://www.googleapis.com/auth/drive.readonly`, `openid` and `email`
    (which the token answer spells `https://www.googleapis.com/auth/userinfo.email`).
    The Drive scope is a restricted one, so the operator registers an OAuth client that
    the store treats as internal to the org's workspace; a public client needs the
    store's verification first. `drive.file` with the store's file picker reads only
    files picked in a Loom page, never a folder's later files or the recordings folder,
    so it is not offered. The store's device grant does not issue Drive scopes.
  - `notion`: the public-integration OAuth, where the person picks the pages to share on
    the consent page. The operator registers read-content capability only, without
    write, comment or user-information capabilities. The OAuth flow has no documented
    scope parameter; token introspection can report an opaque scope, without a
    documented mapping to capabilities. Neither that value nor its absence proves the
    registration is read-only. The registration is the permission bound; a display
    email is optional because reading it needs a separate user-information capability.
  - `linear`: an OAuth application with the `read` scope and `actor=user`.
- `GET /v1/connect/<kind>/callback` exchanges the code. Each granted scope is mapped to
  its canonical name, and a granted scope outside the kind's set refuses the connection.
  The callback stores in `loom.connected_accounts` the canonical subject, the kind, the
  store account's id, optional display email, scopes and refresh token. The store id and
  email describe the connected account; neither changes the person's Loom identity or
  grants namespace access. A usable refresh token is required for ongoing sync,
  including for `notion`; a missing token refuses the connection instead of falling
  back to storing an access token. The refresh token is sealed under the purpose
  `connected_accounts.credential`, which `loom secrets reseal` covers. An access token
  is held in memory only. The optional display email is sealed separately under
  `connected_accounts.email`; neither value is copied into a source row.
- Refresh for a source retains its account generation and source binding across provider
  work. One reservation owns the account generation at a time. A successful rotation
  is sealed only while the owner, account fence and reservation remain current; source
  or requesting administrator loss then refuses delivery without discarding that rotation.
  Disconnect, replacement, erasure or deactivation cannot be undone by an older refresh. A cancellation or lost response
  does not prove the provider left its token unchanged, so a retry needs the provider's
  documented recovery guarantee. Missing expiry metadata does not justify an invented
  lifetime or permanent access-token fallback.
- Each native HTTP call receives an internal `CheckedAccess` checkout rather than an
  ordinary credential string. It retains the owner, source id and connection generation,
  rechecks standing after pacing and before dispatch, and rechecks after the bounded
  response stream closes. Its deadline covers those waits and the body read. It cannot
  be converted into a shared credential or serialized, and it forwards credentials only
  to the provider's fixed native API paths, without redirects. A source changed during
  the request discards the result.
- Provider token contracts differ:
  - `gdrive` can omit a replacement refresh token. Retain the existing refresh token in
    that case. Revoking a token affects the person's grant across the OAuth project's
    clients. Use a project dedicated to document connections; unrelated applications
    must not share that revocation boundary. Other affected connections stop when
    refresh is refused.
  - `notion` refresh replaces both access and refresh tokens. The authorization guide
    requires the pair, while the response reference permits a null refresh token; a
    reply without usable replacement material is unavailable. The documented REST flow
    supplies no token lifetime, PKCE or lost-response recovery guarantee to assume.
  - `linear` refresh replaces both tokens and renews the refresh token's 30-day lifetime.
    Track access expiry from `expires_in`. The provider documents a 30-minute recovery
    window for a lost successful refresh response, excluding revoked or replaced
    credentials; this does not permit retrying another provider's rotation.

  These contracts follow the stores' authorization references:
  [Drive](https://developers.google.com/identity/protocols/oauth2/web-server),
  [page-store authorization](https://developers.notion.com/guides/authorization/overview),
  [page-store refresh](https://developers.notion.com/reference/refresh-a-token),
  [capabilities](https://developers.notion.com/reference/capabilities),
  [token introspection](https://developers.notion.com/reference/introspect-token) and
  [tracker authorization](https://linear.app/developers/oauth-2-0-authentication).

- A connection belongs to the subject that made it, and only that subject's sources use
  it. Its live reads (a live search, a fresh read, a permission recheck) run for the
  subject's own sign-in session and for a personal agent token the subject minted with
  `live_accounts` ([whom a leg runs as](live-broker.md#whom-a-leg-runs-as)); connecting,
  adding a source, changing its items, probing and retiring one take the session.
  `connection.list` and `connection.disconnect` act on the caller's own; an erasure of the
  person deletes its connections and retires their sources
  ([erasure](#erasure-and-audit)). An org admin sees in admin Users which kinds each person
  has connected, never a token or the store account's email.
- Connecting again with another store account replaces the connection and stops the
  sources that used the old one, as a disconnect does: their items were chosen for the
  old account.
- Every path that ends a connection (`connection.disconnect`, connecting again with
  another store account, a SCIM deactivation for every subject it revokes, an erasure of
  the person, a restore) ends it in one order: it unseals the credential into memory,
  clears the sealed credential and marks every source that uses it inactive (the part
  that fails closed), and only then revokes at the store with the token in memory, best
  effort, under a short timeout and outside any lease or claim, as SCIM revokes tokens
  past its leases; a revoke that hangs or fails leaves the credential cleared. Local
  disconnection is complete independently of remote revocation. The page store's
  [revocation reference](https://developers.notion.com/reference/revoke-token) documents
  access-token revocation, without promising refresh-token or whole-grant revocation.
  An access-token revoke therefore cannot be reported as invalidating its refresh
  family. If only refresh material is available, bounded refresh solely to obtain an
  access token for revocation may follow local inactivation; no replacement credential
  is persisted. An unavailable or unproven remote revocation remains so, and the person
  can remove the integration's grant at the store. The sync worker then retires those
  sources' mirrored documents. A turn also checks the owner: a
  source whose owner subject is revoked, deactivated, or no longer holds `writer` on the
  source's namespace is stopped (written inactive under the source lease,
  `status: owner_inactive`) and goes as a removed source does, so a missed hook fails
  closed.
- A subject's revocation stops the connections it ends in the org it holds in, and reads
  no other org's: `person.remove`, an org admin's `/v1/admin/revoke_subject` and a
  revocation an identity provider's security event sends stop that org's, and an end
  user's key those of the org it names. The same subject name in another org is another
  person, whose connections stay. A revocation that holds in every org (an operator's with
  no org, a service account's, the deployment's SCIM token's) reads every org's
  connections and stops each one that the revocations in its own org end; in a request that
  work is the request's private work, which counts in none of its figures ([query
  attribution](clickhouse.md#query-attribution)). In one org the stop's statements carry
  `knowledge.connected_accounts.stop_subjects` after the request's tag (private work sends
  the op alone), and every statement the request sends after the stop carries the
  request's own tag.

A connected source reads the person's own files, the files and folders shared with them,
their recordings folder, and the pages and projects they can read. It reads no
directory, so it expands no group ([below](#who-may-read)).

### Covered items and duplicate registrations

A connected source does not store an item that a central copy already gives its owner. A
central copy belongs to an active source of the same org that holds its own credential
(`credential_mode: shared`), is not a worker source, and reads the same upstream tenant:
a page store's workspace, a tracker's organization or a chat workspace's team. The tenant
key is `<kind>:<tenant id>` as the upstream reports it to the credential
(`server/knowledge/app/source_covering.py`), never the credential's subject, so two
credentials of one tenant name one tenant. A shared source learns its tenant when it is
added or its credential is rotated and keeps it in its options (`tenant_key`); a shared
source that holds none asks for it after each turn that ends ok, one more upstream
request, until it learns it. A connected source keeps its tenant in its sync state. A
page store's is the workspace its owner's connection was granted in, read from the
connection. A tracker's, whose connected source reads projects alone, is its
organization, asked of the upstream with the token its project turn already holds once
the org has a central source of its kind. Covering never refreshes a connection. A
meeting store's tenant is the account its credential names, read from the credential with
no request; no connected source reads meetings, so it covers nothing and only warns. A
kind whose upstream reports no tenant (Drive, GitHub) covers nothing and warns of nothing.

Before a connected page store or tracker turn fetches an item, it asks whether a central
copy covers it:

- the central source holds a live copy at the item's address: in its namespace when its
  copies are read collection-wide, or in the namespace's one live mirror when they are
  read per item;
- that copy admits the connected source's owner as the pass reads it, with no request
  auth, since the owner is not calling. Every reader of a copy reads its namespace, so
  the owner's own grants must give them at least viewer on the central source's
  namespace (`sharing.person_role`), whichever way its copies are read. A collection-wide
  copy then admits the owner while a read of its namespace serves it: a native source
  whose admin chose `withhold` serves none of its copies while its deletion clock is past
  its bound or unknown, a new source's before its first complete listing included. A
  per-item copy admits an owner whom its access list names by a spelling the directory
  ties to them (`aliases.aliases_of`), while its source's last listing started within
  `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`.

A group, domain or link share on a per-item copy admits no owner here, so such an item
stays the owner's own copy. A read that fails covers nothing that pass, and the owner
keeps their copy. Every one of these reads is a decision read, sequential and with the
query condition cache off. An item the source's retention or exclusion rules keep out is
recorded as kept out before it is asked about, and is never covered. A covered item is not
fetched, and a turn that handled every listed item keeps the count in its sync state
(`covered`); a turn that fails or stops short keeps the count before it. A covered page
store page is still read for the child pages it holds, once a revision and at the cost of
one of the pass bound, and is neither converted nor written, so a child page no central
copy holds is stored all the same; the revision read is kept in the sync state
(`covered_pages`). A read that fails for a reason that may pass waits as a fetch does and
is given up after as many passes, and the page keeps the child pages it held meanwhile.
The copies of covered items the source stored are retired after its listing as items
that left the source's scope (`scope_change`), a page at a time within the pass bound; a
copy a legal hold keeps stays, and unread holds retire none, so the next pass decides it
again. Their removal records name cause `store_retired`, as a chat channel dropped from a
source's scope does: a restore brings a copy back, and the next pass retires it again
while the central copy covers it. The check runs at every pass, so an item the central copy retires, or stops
admitting the owner to, is stored again at the next pass. A turn decides the addresses of
each listing page it holds, up to 500 at a time, before it handles them, in as few
statements as a parameter carries for every central copy together: a page store's
listing and a tracker's project documents. An address found otherwise, such as a page
store's child page, is decided alone.

`knowledge.source.inspect` answers `covered` to the owner of a connected page store or
tracker source once a complete turn counted it. The source card's Coverage section shows
it as Covered when it is above 0, and Settings → Connected accounts shows the sum for
each provider (`connection.list`'s `covered`), each read from the sync state under the
namespace's live mirror where the turns write it. Either read of a mirror marks the
request.

An add of a shared source whose tenant another active central source holds stores the
source and answers a `warnings` entry with `code: already_registered`. The warning names
each such registration whose namespace the caller reads, and counts the others as
"another registration (an org admin can see where)". An upstream that does not answer
the credential's tenant leaves the add unchecked, which `degraded` names
(`tenant_unread`), and the source learns its tenant after its next turn that ends ok.
`duplicate_reason`, at most 200 characters, records why both are kept: it is sent with
the add, or alone in a `knowledge.source.update` by a namespace admin, where `''` clears
it, and inspect shows it. A chat source's add warns of nothing: sources of one team each
read the channels they name, several of them in one namespace too, so a second one is no
duplicate. The items two of them both hold are still counted, as below.

After a turn that ended a full listing (a full and complete turn, or one that finished a
page store's workspace walk or a chat source's channel walk), a connected or central
source counts the item addresses it and each other central registration of its tenant
both hold, one statement per registration and at most 20 registrations, and keeps the
counts in its sync state. A connected turn counts against the registrations its cover
already read, so it reads the org's source registry once. Each statement reads the other registration's copies only at
the stored addresses the source's own items would have there, on the documents table's
key, so a person's small source counted against a large central one reads its own share
of it. Inspect answers the counts as `overlaps`, most first, naming only the
registrations in namespaces the caller reads. A count describes the copies of both
registrations, so one against a registration whose copies are read per item goes to no
caller, and a shared source whose own copies are read per item answers none, as a mirrored
source's other counts do. A connected source's owner, who reads every copy of it, reads
its counts from its row in the mirror. The counts hold no person data.

During a rolling upgrade an N-1 replica's connected turn stores every item: wider
storage, never wider reads, since a connected copy reads for its owner alone
([rolling-upgrade rule 999](rolling-upgrades.md#the-rules)). An N-1 rewrite of a source's
row drops `tenant_key` and `duplicate_reason`. The tenant is learned again after the next
turn that ends ok, and a dropped reason is set again with an update.

#### Consolidating duplicate registrations

`knowledge.source.list_org` `rows: "duplicates"` lists each active registration whose
tenant another one shares (`source_covering.duplicates`, one read of the org's sources
holding their own credential): a central one of a known tenant, chat kinds left out
(`source_covering.duplicable`), in (namespace, name) order under the org-wide scope and
the cursor binding of the other rows. Each row names the other registrations of its
tenant whose namespace the scope admits, each with its `duplicate_reason`, and counts the
rest.

`knowledge.source.consolidate` (`server/knowledge/app/consolidate.py`) keeps one
registration, the survivor, and retires the others named into it. The handler admits an
org admin's own authority in the org and, for each namespace named, its admin; a
namespace the caller does not administer answers `SOURCE_NOT_FOUND`, as for a missing
source. Every registration named must be one Duplicates lists, of the survivor's tenant
(`not_central`, `not_same_tenant`), and each one read per item must have a single live
mirror its copies are found in (`copies_unresolved`, 409). A copy in a mirror is read on
a request marked as reading one, as private work.

The dry run reads the following, with the live grants on every lineage named read once.
The confirm reads again under the lease what it decides on, never who loses reach or the
offers, and reads the item names, labelled rows and decisions only once its hash matches:

- who loses reach: the people `collection_readers` counts on the namespace of each
  registration the confirm retires and not on the survivor's; while `everyone` reads such a
  copy and not the survivor, `everyone`; and while a public grant opens such a namespace
  and not the survivor's, `public`. A registration kept with `keep_reason`, or extended,
  stays, and its readers with it, so it is left out. A person is named only where a grant
  that admits them is one the caller may list: on the retiring namespace, or on a
  collection above it where `sharing.roles` gives the caller viewer, as `grants.list`
  needs (`collection_readers.listed_to_caller`). `losing_reach_truncated` says more lose reach
  than are named, and `losing_reach_count` how many people do, named or not: with
  `everyone`, the org's people the retiring namespace's readers count, less the
  survivor's;
- the grants it offers: each subject the caller may list granted read on a retiring
  copy's lineage whose people include someone losing reach, offered at viewer on the
  survivor's own namespace, a group's or `everyone`'s only when that is a collection,
  with the other active sources at and under it that every reader of their namespace
  reads (`source_passes.counts_shown`) and the consolidation does not retire, in the
  namespaces the caller reads (`authz.readable_among`), and their item counts, and the
  renewal dry run `grants.create` takes for it (`collection_wide_ack.renew_for_grant`),
  read side by side. A source read per item or by its owner alone is not listed: a
  grant opens of its copies only those an item's list admits. Sources of a namespace
  whose grant cannot be verified are left out too: the answer's `degraded` names
  `identity: source_opens_unverified`, and the dialog then says a grant may open more
  sources than listed. The grants are separate widenings, confirmed through
  `grants.create`: each keeps its own acknowledgement renewal, person check and audit
  row, and changes the grants the consolidation's hash covers, so the dialog runs the
  dry run again after it. A public grant is not offered;
- per retiring registration, the item addresses it holds, those the survivor holds too
  (`documents.shared_items`), and the first 2,000 of its copies split by whether the
  survivor holds each item (`documents.item_addresses`: a page of its stored addresses
  read from its bound on the table key, then the survivor's copies at those addresses).
  Of those, the items only it holds are named to the caller where the item's list admits
  them (`item_check.check`) for a per-item copy, and to its namespace's admin for a
  collection-wide one, less those a read leaves out, as inspect names none: a source
  withheld past its deletion bound (`copy_freshness.served`) and a row the caller's label
  condition hides (`documents.label_hidden`). They stay in the count. For a per-item copy,
  the labelled and kept rows carrying an item only it holds are counted
  (`labels.rows_carrying_items`), which are served to nobody once the retiring copy goes
  and listed `label_item_gone`. Last, the decisions mined from its copies in its namespace
  (`decision_lineage.source_decisions`): a mirror's documents are never mined.

The counts, and the outcomes and refusals they decide, go only to a caller served every
copy they count: the survivor's, each retiring registration's, and those of the tenant's
other registrations kept without a reason, whose copies the survivor's readiness counts
(`consolidate._served`). A copy read per item lives in a mirror, where each item's list
decides who reads it, so no label state vouches that a caller reads every copy there:
while one of those registrations is read per item, the counts go only to a request that
reads every copy, one with no principal and not narrowed to an audience
(`context.reads_every_copy`), as every count of a mirror's copies does, and another's
label state is not read for them. A source read collection-wide keeps its copies in their
home namespace, never in a derived shadow, so such a copy carries no label set and is
hidden only by a removal entry whose rule lapsed. Each of those namespaces is judged by
its removals alone (`served_counts.copies_served`): the caller's label scope read them
and holds every lapsed entry of it (`LabelScope.leaves_out`), whatever label sets its
shadow holds. This is decided before any count is read: in the dry run once the
registrations are read, in the confirm under the lease. A request that reads every copy
is answered every count. Any other caller's dry run reads no copy and answers
`counts_withheld: true`, with `read_per_item: true` where a registration is read per
item:

- each retiring registration's `items`, `shared`, `only_here`,
  `only_here_named_truncated`, `labelled_rows` and `labelled_rows_truncated` are null and
  `only_here_named` is empty;
- its `outcome` is null where `extend` or `keep_reason` is sent, since `only_here` decides
  it, and who loses reach counts such a registration as one the confirm may retire;
- nothing the copies decide refuses it (`not_extendable`, `labels_not_repointable`, the
  readiness's `copies_per_item`), and no `preview_sha256` is answered but for the
  retirement without counts below.

The decisions are counted for every caller, each judged by its own row. Where its labels
may hide a copy, such a caller's confirm answers `VALIDATION_FAILED` (422, `reason:
labels_leave_rows_out`) before any count is read. Where a registration counted is read
per item, the caller's label state is not read, so neither that refusal nor the ones
below for a label state that cannot be judged apply: the confirm runs without counts or
is refused, as below. Where the removals cannot be judged, no caller is served the
counts, and `copies_served` reads the scope's flags in the order
`namespace_labels.short_scope` does. Removals that went unread, or a gate check that
holds a lapsed entry that could not verify (`removals_unverified`), or a scope that could
not be read at all, withhold the dry run's counts with `knowledge.source.consolidate:
label_scope_unread` in `degraded`, and refuse the confirm with `BACKEND_UNAVAILABLE`
(503, `reason: label_state_unavailable`, retryable); the dashboard says to reopen the
dialog to retry. Removals read but more than `label_removals_max` (`summary_unread`) hide
those rows from every caller: the dry run notes `label_removals_past_bound`, the
dashboard names the setting, and the confirm is refused as `short_scope` refuses it, 503
`label_state_unavailable` with a text that names `LOOM_LABEL_REMOVALS_MAX`, until the org
holds fewer entries or an operator raises it. So the labelled rows a per-item retirement
leaves served to nobody, which sit in any namespace's shadow under labels each item's
list decides, are counted only for a request that reads every copy. An offered grant
counts the items of a source it opens only where the caller is served every copy of that
source's namespace, and answers them null otherwise. Each namespace is judged apart
(`served_counts.copies_served_apart`): a gate check that could not verify nulls that
namespace's sources alone, and removals unread or past `label_removals_max` null them
all, noted only by the counts. A label scope that cannot be read nulls them all and notes
`knowledge.source.consolidate: opens_label_scope_unread`, so `label_scope_unread` and
`label_removals_past_bound` come only from the decision on the counts. In an org that may
hold a labelled row the request's store figures are held back
(`served_counts.held_back`). The `labels_not_repointable` check below, which reads
whether any labelled row of the org carries a per-item copy a collection-wide survivor
holds, runs only for a request that reads every copy: a retiring registration read per
item withholds the counts from any other.

Where a registration counted is read per item, a request with a principal, or narrowed to
an audience, still retires the registrations named when it sends neither `extend` nor
`keep_reason` (`consolidate._uncounted_refusal`). With no option every registration named
retires whatever its copies hold (`_outcome`), and `preview_sha256` covers no count, so
the dry run answers it, the same hash a request that reads every copy is answered, and the
confirm runs without reading a count. The survivor's readiness counts no copy
(`copies_per_item`), as a removal by hand checks none; its permission clock is still
checked. The steps are the consolidation's: `repoint` re-points the labels and edges
citing every copy, and the removal removes every copy, since both are the request of the
registrations' admin, not a read; the answer holds no count. How long the confirm runs,
and whether a label that a write moved meanwhile answers `labels_moving`, follow the
copies it acts on, as a removal by hand's do. The decision to run it reads the options
and the registrations' `access` alone, no copy, no count and not the caller's label
state: a caller whose labels may hide a collection-wide copy, or whose label state cannot
be read, confirms it too, as it may remove the duplicate by hand, and is answered no
count. Two cases stay refused before any count is read, in this order, and their dry runs
answer no hash:

- a registration read per item retiring into a survivor read collection-wide, whatever
  options are sent: 422 `per_item_into_collection_wide`. A label entry names only a
  per-item copy, since one naming the survivor's copy would widen who reads the row to
  every reader of its namespace, so the consolidation refuses while a labelled row carries
  the retiring copy of an item the survivor holds (`labels_not_repointable`, below), and
  whether one does turns on copies each item's list decides. Pick a survivor read per
  item, or finish by hand;
- otherwise `extend` or `keep_reason`, whose outcome `only_here` decides: 422
  `read_per_item`.

The dashboard's dialog offers this confirm where a dry run with `read_per_item` answers a
hash, and otherwise the steps by hand.

A consolidation the confirm above refuses is finished by hand with the writes it makes
itself, and its dialog gives these steps. First grant the readers who lose reach, through
the grants the dry run still offers. To keep the duplicate's items, add the entries
of its item list the survivor's lacks to the survivor (`knowledge.source.update` with
`add_items`), the update `extend` makes, to a survivor that reads an item list: send only
the missing entries, since one the survivor names in another form replaces the survivor's.
After the survivor's next complete listing, remove the duplicate with its documents
(`knowledge.source.remove` with `delete_documents`), the removal `retire` runs, which
removes its copies as the consolidation does. Or keep it with `knowledge.source.update`
and `duplicate_reason`, as `keep` does. The survivor's items and the duplicate's copies
end as the consolidation leaves them. What differs is the re-point the consolidation runs
before the removal:

- where both copies are read per item, a row whose label names the duplicate's copy of an
  item both hold keeps naming it, so it is served to nobody and listed `label_item_gone`,
  where the consolidation moves it to the survivor's copy;
- where the duplicate is read collection-wide, the decisions citing its copies gain no
  edge at the survivor's copy, and the removal's cascade judges them as for any removed
  source.

By hand, none of the consolidation's checks runs (the survivor's readiness,
`labels_not_repointable`), no `source_consolidation` evidence is recorded beside the
update's and the removal's own records, and the readers who lose reach keep it only
through the grants the dry run still offers.

Where neither the survivor nor a retiring registration is read per item, the counts are
withheld for another registration of the upstream kept without a reason, one the
consolidation does not name, and the retirement without counts above runs. To send
`extend` or `keep_reason`, or to have the survivor's readiness counted, finish that one
first: remove it by hand as above, or record its `duplicate_reason` if it stays. It then
leaves the registrations the consolidation counts, and the op runs for an admin whose
labels hide no copy, with its counts and checks. The answer does not name the
registration that withheld the counts; `knowledge.source.list` answers each
registration's `access`.

A label entry names a per-item copy by its mirror, whose list the item check reads, and a
collection-wide copy has no list to name. So a per-item retiring copy whose survivor is
read collection-wide refuses `labels_not_repointable` (409) while a labelled or kept row
carries its copy of an item the survivor holds too (`_require_repointable`): retiring it
would serve the row to nobody, where the readers of its namespace who read the survivor
should keep it. The dry run reads the first page of its copies; the confirm reads every
page once its hash matches, before it changes anything. A registration kept with
`keep_reason`, or extended, stays, and its rows with it.

`preview_sha256` covers the registrations by id with the `outcome` of each, `extend`,
`keep_reason` and the live grants on every lineage named, never a count. An outcome that
changed since the dry run answers `preview_changed`, as an extended registration's does
once the survivor's next listing holds its items and it retires, so a new dry run lists
its readers before any confirm removes it. `extend` adds the entries of a retiring
registration's item list that the survivor's lacks; where the survivor reads no item list,
or its list names every entry already, it adds nothing and refuses `not_extendable` (422),
since only the survivor's selection and its next listing decide whether it takes those
items. A confirm takes a survivor's list that names every entry as the extension in place,
as a confirm sent again after its `extend` step ran finds it: it records the step under
the same id and adds nothing. The confirm is a person's act over HTTP
(`document_rules.require_person("consolidation")`), and one without a hash is refused
before any read (`preview_required`). It runs under the cluster lease of the org and
tenant and reads the registrations inside it, so a confirm that waited on another finds
what that one retired as retired. It checks the survivor's readiness, reads each retiring
registration's counts where it is answered them, checks the hash, and only then reads the
rest of what the dry run shows and every page of the labels check. Then for each retiring
registration it records each step before running it as a `source_consolidation` evidence
record
(`governance_journal.EVIDENCE_KINDS`, which `loom reconcile` reads and never makes again),
with a record id every attempt at the same confirm shares
(`governance_journal.evidence_change`). Only the reads of copies in a mirror run as
private work, on a request marked as reading one, which keeps its logs and metrics
private; the steps' writes run outside it and keep their traces.

- `keep`: the registration stays, with `keep_reason` as its `duplicate_reason`, stored
  through `knowledge.source.update`;
- `extend`: those entries are added to the survivor's (`knowledge.source.update`
  `add_items`), and the registration stays until a later consolidation, after the
  survivor's next listing, finds nothing only it holds;
- `repoint`, then `retire`: each item both hold, in pages of 1,000 of its copies, is
  mapped to the survivor's copy. For a collection-wide retiring copy every decision
  citing it gains an edge at the survivor's copy, its pass naming the consolidation
  (`decision_lineage.repoint_edges`); where both copies are read per item, each per-item
  label entry naming the retiring copy names the survivor's (`labels.repoint_items`), and
  a live row still carrying a label it re-points, one a write moved meanwhile
  (`labels.repoint_left`), answers `OVERLOADED` (503, `reason: labels_moving`,
  retryable) before the registration is retired, so the same confirm sent again
  re-points it. The registration is then removed with its documents
  (`knowledge.source.remove` with `delete_documents`), which records its own removal and
  whose cascade keeps each decision citing a live document elsewhere and applies the
  derived-record rule to the rest.

Each step is idempotent, so a confirm sent again after a failure repeats none a previous
attempt finished: it skips a registration already retired, by it or by another confirm it
waited on, and writes no edge, label entry or item list entry twice and no second record.
Links name an item's upstream address, which
the survivor's copy shares, so none is rewritten. A busy tenant lease answers
`OVERLOADED`; a lease a step takes past it answers as that step does.

The survivor's readiness, checked before any retiring registration's copies are read,
refuses `consolidation_blocked` (409) with its `measure`: its items stored more than
`COPIES_PER_ITEM_MAX` (1.05) times per item across the tenant's other central
registrations kept without a reason, each counted, eight side by side until the count
passes the bound, and one read per item whose copies cannot be found refusing
as a count it cannot make (`copies_per_item`); or its permission clock, as its newest
catalogue clocks row holds it, more than `LAG_MISSED_S` (7 days) past its bound, or not
known for a survivor read per item (`permission_lag`): no clocks row, a body this build
cannot read or no listing yet, as the clock's own state fails closed. A collection-wide
survivor keeps no permission clock. A person's connected copy is not counted: a connected
source stores no item a central copy already gives its owner
([covered items](#covered-items-and-duplicate-registrations)), so the registrations
alone decide whether the survivor can take the tenant's copies. Nothing new is stored
about people. An N-1 replica answers the op `UNKNOWN_OP` and refuses `rows: "duplicates"`
as an unknown value, and the dashboard shows no Duplicates table then.

### Org-wide crawl

A `crawl` source's credential is a service-account key whose client id the org's workspace
administrator granted domain-wide delegation for `drive.readonly`,
`admin.directory.group.member.readonly` and `admin.directory.user.readonly`. Its
`crawl_options` field holds `directory_subject` (a workspace administrator the directory
reads impersonate) and `subjects`: people (emails) and groups (group emails), whose
members the directory read lists at each turn, at most 2000 people, and at most 2000
member rows of any type in one group (neither a setting). For each person the sync
exchanges the key for a token that impersonates them (the JWT bearer grant with `sub`) and
lists the source's items as them. A typical config is a `filter` with `kinds: [docs]`
and `name_contains` over a group: every member's matching Docs, meeting notes among them,
without anyone connecting. Each turn's expansion leaves out every person SCIM has deactivated or deleted
([erasure](#erasure-and-audit)).

The probe checks that the delegation grants no write on what the crawl reads: it asks
for each of the three scopes, which must be granted, and for
`https://www.googleapis.com/auth/drive`, `admin.directory.user`, `admin.directory.group`
and the distinct `admin.directory.group.member` write scope, which the store must
refuse; a credential the store grants any of them is refused (`CREDENTIAL_REFUSED`). A
network failure, a rate limit, a 5xx or the registration's deadline answers
`BACKEND_UNAVAILABLE` instead, since the store refused nothing: retryable from `check`,
while `add`, `update` and `rotate` report `retryable: false` as non-idempotent ops,
although a failure before the commit wrote nothing. It cannot prove the delegation
grants nothing else (a mail scope, say), and the page says so to the admin who registers
it. The audit rows of `add`, `update` and `rotate` record the configured subjects as
keyed hashes (an HMAC under the root secret, as SCIM's audit rows hash a subject, so a
list of the org's addresses does not reverse them). Audit rows also record the scopes
granted and the number of members resolved: the audit trail outlives erasure and keeps
no crawled person's address.

Registration, update and rotation require a current org administrator who also
administers the source namespace, and so do `check`, `sync_now`, `remove`, `exclude`
and an update of `discover_org_wide`, `group_evidence` or `paused`. A caller that check
refuses is answered `CREDENTIAL_REFUSED`, as a refused credential is, and so are `check`
and `update` when the source's registrant fails it. Where a grant, account or namespace
classification read that the check needed failed, it answers `BACKEND_UNAVAILABLE` with
a `retry_after_s` instead: the check could not tell, and the same call may pass once
the read does. Every one of those ops but a registration's `add`, `update` and `rotate`
marks that answer `retryable`, since it checks before it writes; those three report
`retryable: false`, as for a provider failure. Each approval binds the signing-key
lifecycle, canonical registrant, exact selectors, items, credential hash, verified
Workspace customer and source generation. Workers recheck that authority after provider
and model waits and under the source lease. The process that runs the workers reads the
signing keyring and the revocation list at its start and keeps both current, whether it
also serves requests or is the workers' own process, and `loom knowledge sync` reads
both before its pass and keeps both current while it runs; a turn that starts while
either is unread or older than `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` is refused, and
the next pass, or the next run of the command, tries again. An indexed read uses the
same local approval without opening a credential or contacting Google. Only a complete
union listing stamped with the source generation admits copies; updating a registration
cannot reuse its old listing. A check reports delegation standing without document
titles or counts.

An approval lasts as long as the credential that registered it: it ends when that
token expires, when its session or subject is revoked, or when its signing key
retires. The crawl then stops and its copies stop answering reads. While the
approval holds, any `knowledge.source.update` reapproves the source under the
caller's credential. Once it has ended, an administrator renews it with
`knowledge.source.rotate`, giving the service-account key again. Register with a
long-lived administrator token, not a sign-in session's access token, for a crawl
that must keep running.

A person SCIM has deactivated or deleted is left out of the expansion: each person's
Workspace addresses (primary and aliases) are checked against `scim_users` in one read,
since a SCIM id is the uuid5 of the email. The same read runs at every checkout of that
person's Drive grant, so a deactivation during a turn stops that person's reads and the
publication that would follow them. A reactivated person is expanded again on the next
turn. A selected person or group member the Workspace has suspended, archived or moved
to another customer is left out the same way; a selection whose every person is out
still registers, with no members. A selected address the Directory does not know
refuses each turn until an admin updates the selection, so a typo is not read as a
departure.

## Access follows the source

A source's `access`:

- `namespace`: every reader of the namespace reads every document, as today. The only
  mode for a `shared` source of a store whose permissions the sync does not read
  (`notion`, `recording`), and the default for `shared` `gdrive` and `linear` sources.
- `mirrored`: a document is shown only to a reader the store says may read it. Required
  for every `crawl` and every `connected` source. A `shared` source takes it from the
  options that read a private container's members, or at add from `access: "mirrored"`,
  which only a kind whose conformance run proves it keeps each item's permission list
  (`document_permissions`, so `gdrive`) accepts: `mirror_capable` in
  `server/knowledge/domain/sources.py`. Another kind answers 422 `BAD_CONFIG`,
  `reason: capability_missing`. The tracker's per-item path stays its `private_teams`
  option. An add whose options read a private container's members, or whose recording
  audience is `participants`, takes `access: "mirrored"` as it takes no `access`, and
  refuses `access: "namespace"` (`reason: access`). Drive gives a file's permission list
  only to an account that may share the file, so a `gdrive` add with
  `access: "mirrored"` asks for the list of the newest file its probe lists and refuses
  the add (`reason: permissions_unread`) when the store refuses it: each copy would be
  read by nobody.
- `observed`: a `shared` source of a store that hides per-item sharing keeps one copy of
  each item in the mirror, read only by the people who presented their own account to
  the source and whose own complete listing held it ([observed access](#observed-access)).
  Only a kind whose conformance run proves it lists per person (`person_listing`)
  accepts it.

The choice is made once, at add. `knowledge.source.update` takes no `access` and names
one sent in `ignored_args`, since a switch would leave copies read under the other rule;
a source changes it by a removal with its documents and a new add, under another name
for a mirrored source, which keeps its name once removed. A `shared` `gdrive` source read
per item answers `check`, `rotate`, `sync_now` and an update of its items, file kinds,
kind options or config with 422 `SOURCE_NOT_SERVED` naming that removal: its turns keep
their own sync state under the mirror, which those ops do not read. A `shared` add with
`access: "mirrored"` answers 503 `OVERLOADED`, `reason: rollout_incomplete`, until every
live process runs a build that reads a list's [origin](#the-permission-list) (its dry
run is answered), and is refused with `mirrored_sources_off` while mirrored sources are
off or sign-in is not required.

`knowledge.source.list`, `inspect` and `add` state who reads a source's copies in
`access_rule` ([who reads a source's copies](../features/knowledge.md#who-reads-a-sources-copies)).
Its policy, reason, limits and `stores_copy` are a function of the source's kind,
credential mode and `access`, which every reader of the namespace is shown, and of the
two deployment switches named below; `later_matches` follows from the items and goes
only to a caller who is shown them. The rule reads nothing a mirror holds. One
function computes it (`access_rule` in `server/knowledge/domain/sources.py`), and the
sync writer asks the same predicate (`owner_only`) when it stores a document's list.
A source worker's registration takes its rule from its mode, reader policy and paused
flag ([the registration's access rule](mcp-source-worker-boundary.md#the-registrations-access-rule)),
and answers `later_matches` as `false` to every reader.

The model has four parts: mirrored documents live in a companion namespace no grant
opens; each document carries its permission list; every read through that namespace
checks the list and fails closed; and every complete listing reads the lists again. One
rule holds them together: nothing derived from a mirrored document (its address, title,
text, counts or existence) enters a Loom record outside the mirror or an answer to a caller. An op
that is not a checked leg (a source's probe, status or `remove`, an erasure's receipt)
therefore answers codes for what a mirror holds, never a count, title, file id or
address, and a code that depends on the mirror's rows (a residue failure) reads as the
same code for any cause. The exceptions are these:

1. A checked leg's answer to its reader, every field of which depends, of the mirror,
   only on the items that reader was admitted to, and otherwise only on the request and
   on whether the leg's reads succeeded.
2. The rows a marked request leaves, and every read of them (its own answer falls under
   exception 1, so a marked `memory.ask` still answers its `synth_*` fields to its
   caller):
   - Its spend (input, output and embedding tokens, and cost) depends only on what
     exception 1 lets the answer depend on: no model or embedding call runs, or is
     chosen, on a mirror candidate before the check. It counts in its namespace's totals
     and cap. Except to an org admin of the org on a token it uses itself, it shows
     only in the per-namespace-day total and in
     `cost.budget_status`'s live namespace or org total, and every other `cost.summary` dimension leaves
     it out. The fold carries ops, those tokens and cost only, and leaves marked
     requests out of `errors` and the latency figures. A viewer can still difference a
     live or daily total around another person's marked request and so learn that
     request's spend; that residual is accepted. Named-user caps also count marked
     spend. Their public status exposes the cap and whether the user or namespace
     ceiling is reached, but exact user spend and percentage are `null` except to an
     org admin of the org. User warnings expose the selected user, cap, warning share and
     threshold crossing, with exact spend withheld from every recipient, including an
     operator's configured inbox or webhook. Namespace warnings retain the allowed
     namespace total. These policy signals expose bounds; an admin changing caps can infer
     tighter bounds. That residual is accepted, not a claim of full noninterference or a
     grant to marked work, models or outcome fields.
   - Its work figures (statements, rows and bytes read, chunks injected, `llm_calls`,
     `response_tokens`, the stored duration) and the outcome fields a model call can
     change (`success`, `error_code`, `status_class`) go to a platform admin only, in
     the deployment's event views. Who called, which operation and when (`subject`,
     `operation`, `ts`, `request_id`) show in the event reads and the SQL surface's
     events view (`sql_v1_agent_events`), which list each marked call of a source
     worker. Where a worker subject serves a single per-item source, a viewer can
     therefore count that subject's calls per turn, such as its `put` calls between a
     claim and its commit: a per-turn count of the items it wrote or listed, which
     `counts_shown` withholds from every caller elsewhere. That residual is accepted:
     with the operation and the agent masked the rows would stay countable by subject
     and time, and leaving them out would remove the audit trail. Its `model`, and the
     unpriced count that tells of it, go only to an org admin of the org on a token it
     uses itself, in `cost.summary` and `cost.budget_status`. The error-rate and model
     metrics leave marked requests out.
     The answer's `Server-Timing` header carries `app`, `handler` and `provider`, and
     neither store part (`ch`, `pg`).
     The stored argument map keeps only numeric statement/read/injection work fields,
     a closed outcome status, `store_parts_withheld` when the request held its store
     parts back, and the MCP listing the request came from (`toolset`): a label from a
     closed set, named by the caller's connection or header and never derived from
     mirrored content. Result identifiers, document tags, argument digests and error
     prose are omitted. `cost.summary` counts the CPU seconds of its statements
     (compute) only for an org admin of the org on a token it uses itself, as it counts
     those of a request that holds its store parts back
     ([held rows](../guides/debugging.md#1-capture-the-requests-ids)), and its
     namespace-day totals fold in none of them. That the org admin reads them is
     accepted: they own the org's bill, so their compute totals must add up to what the
     org spends, and a call's CPU seconds tell them no more than the response time of
     their own call, the residual a held request already leaves.
   - Its live legs ([live broker](live-broker.md#private-work)) go further: a leg's
     `live.leg` audit row names its registration and operation alone, with no state,
     reason, count or duration for any reader, and its breaker's transitions leave no
     row.
3. A connected source's per-item and per-file codes and `too_many_documents`, to its
   owner, and a source's listing state, as a code, which
   `knowledge.source.inspect` answers in `permission_evidence`: `fresh` (the read check
   holds a current listing for the source), `stale` (it holds none, so it admits nobody
   to the copies) or `unknown` (the state could not be read). `stale` is defined by its
   effect and is one code for any cause: no complete listing inside the stale bound, no
   single live mirror, the owner's connection not confirmed for the request, or a crawl
   whose approval is not current or whose listing is of an earlier generation.
   `unknown` depends on no row of the mirror, since every failed read answers it alike.
   Without it a failed read would answer `stale`, which claims that a sync brings the
   listing back, or `fresh`, which fails open. The code has two readers. A connected
   source's goes to its owner while their standing on the source holds, and to no other
   reader, an administrator of the namespace included: it says whether that person's
   account at the provider still lists the items, which is theirs to know. The state of
   a source no person owns (one read with a shared credential, or by a crawl) whose
   copies the provider's permissions decide goes to the administrators of its
   namespace: it says whether the namespace's copies are current, and nothing about one
   person's account at the provider. An administrator here is a caller whose admin
   grant on the source's namespace is verified, on a deployment that requires sign-in
   and on a request that can be marked and is not narrowed to an audience; a grant
   that cannot be verified answers no state, and a reader who is no administrator
   gets `""`.
4. The deployment's own views, which no op that names a namespace answers: a platform
   admin's admin routes (`/v1/admin/*`, such as `workers.status`), which carry a marked
   row's work figures and a worker's outcome in full, and `audit.mirror_purges`, which
   names each purged document by the digest of its address ([the mirror](#the-mirror)).
   A source's status, probe, counts, clocks, spend and erasure receipts answer a platform
   admin no more of a mirror than any other caller.

The catalogue (`knowledge.catalog`) applies the rule item by item through one function,
`catalog_card.visible_item`. An item of a mirrored source shows in full to a reader one of
its copies' access lists admits, counted from those copies alone (exception 1). An
administrator of a source no
person owns whom the lists do not admit sees its name, confirmation, follow state and
listing state, each a code (exception 3), and nothing counted; anyone else sees nothing of
it, an administrator of a connected source or of a worker's source included. A reader is
admitted to an item through the copies counted under it, which only an item a copy's
address names has (a chat channel): an item whose copies no address names, such as a
folder, admits no reader and shows only to such an administrator, while the
copies a reader may read still count toward the source's total. With sign-in off, or on a
call that carries no principal, the grant check passes any role, so there no caller is
such an administrator. A request narrowed to an audience has no administrator of either
kind ([reading for an audience](sharing.md#reading-for-an-audience)). The source's counts
and clocks are written in its mirror at the end of its sync turn and read in the request's
private scope once the request is marked; an administrator gets the clocks a listing sets
as codes, and their times go to no caller.

The rule covers Loom's records, application logs, spans, metrics and caller-visible
answers. Database-native query, error, mutation, text, profile and trace logs remain
privileged deployment infrastructure, under the same trust as the plaintext tables
and backups. They can retain mirrored addresses, counts and values quoted in errors
after erasure; the database operator controls their access and retention, and any
export of them keeps that privileged boundary. This is the existing
[database-log boundary](assistant.md#stored-data-and-erasure) and
[erasure limit](../features/memory/retention-and-erasure.md#checking-an-erasure-yourself).
The SQL surface and analyst must refuse access to these logs. Loom's statement-capture
files, provider and extractor telemetry, and caller-readable exports remain subject to
the mirror rule.

A memory written from what a copy said carries the copy as a per-item item when Loom can
attribute the write to the read: the copy was read in the write's run, in its MCP
session's run, or by its writer identity (the sign-in session, the bot or the token)
within `labels_token_run_window_s`
([per-item reads and attribution](labels.md#per-item-reads-and-attribution)). The memory
is then served only to the readers every such copy's list admits, or kept for its person
and served to that person alone ([per-item labels](per-item-labels.md)). Content carried
where Loom cannot attribute it is outside the technical guarantee by design: what a person
remembers of a copy or retypes from it, a write made through a credential other than the
one that read the copy, and a write from another run or session once that window has
passed since the read. The read audit records who read which item: each copy served leaves
a [read receipt](read-receipts.md) that names the request, the run and the reader.

A deployment with auth off (`LOOM_AUTH_REQUIRED=false`) has no reader identity to check,
and refuses to add any mirrored source. A deployment with sign-in refuses one until
`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is set, a chat source's private channels kept
for their members (`access: members`, also behind
`LOOM_KNOWLEDGE_SLACK_PRIVATE_CHANNELS_ENABLED`) and a new assignment with mirrored access
included. A mirror is registered only after the latch is set (`mirrors.ensure_mirror`), a
turn that writes a live mirror sets it too, and each boot sets it while a mirror is live
(`session_admission.latch_at_boot`), so [the session refusal](#the-session-rule) holds
wherever a mirror exists, a mirror made by an earlier build that set no latch included.
Auth turned off once mirrors exist makes the mirror legs answer nothing and stops the sync
apart from the cleanup of a stopped source, and the gate still refuses every mirror name;
the cleanup only deletes.

`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` turned off again once mirrors exist:

- **Stops** what reads under a person's connected account or a crawl's approval, whose
  checks read the setting at every read and turn (`connected_accounts._source_standing`,
  `crawl_authority._shape`): no read serves the copies of a connected or crawl source,
  and `knowledge.access.explain` answers them `copy_withheld`. Their turns stop, and the
  copies are kept. It also refuses a live search of the caller's connected sources
  (`live_search._refusal`), a source worker's live read and its setup ops, the add of a
  connected or crawl source and of a tracker source's private teams or a chat source's
  private channels for their members, a new assignment with mirrored access or a switch
  to it (`ops.capabilities` answers `mirrored_sources: false`), and the add or a config
  update of a recording source's attendees audience.
- **Still serves** every other mirror leg, since `source_access.prepare` and the sync's
  `_syncable` read sign-in and not the setting: the copies of a shared source (a chat
  source's private channels, a tracker source's private teams, a recording source's
  meetings), a worker source's kept copy and a source assigned to a worker subject with
  mirrored access are read through their lists, and their turns run; such an assignment
  resent is taken. `access_rule` states each of them as it does with the setting on.
  Turning the setting off does not clear the latch, so the session refusal holds ([the
  session rule](#the-session-rule)).

### A private container in listings

A chat source's channel is a container: its id and its name tell of it as its copies do.
`knowledge.source.list`, `inspect` and the channels and items an `update` answers, whatever
it changes, its added and removed items included, judge each channel by
`catalog_card.visible_item`, the catalogue's rule, through `source_items_view`:

| Viewer                                                    | What it sees of a private channel                                                                                                                                            |
| --------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A reader one of the channel's copies' access lists admits | The channel and its item in full, with `documents` counted over the copies that admit it                                                                                     |
| A namespace admin the lists do not admit                  | Its id, name, status, follow state, waiting age (`pending_since`), confirmation and listing state, and the item's type and id; no count, reading position or oldest day seen |
| Anyone else                                               | Nothing: neither the channel nor its id, in `channels` or in `items`                                                                                                         |

Every channel of a mirrored source (`access: "members"`) is private, and so is each
followed channel whose copies a source of private channels read by the whole namespace
(`access: "namespace"`) does not keep (`slack_follow.holds_copies`): one it waits to read
until its members are told, one the follow limit left out before it was read, one an
older source reads, which may be a channel that source's members alone read, and one
stopped. Every other channel shows to every reader of the namespace, counted over every
copy (`catalog_card.private_item`, which the catalogue's item rows take too). A private
channel with no copies yet admits no member, so only a namespace admin sees it. The
administrator's fields are an allow-list (`listing_visibility.NAME_ONLY_FIELDS`): a field
added to a channel's entry later reaches that administrator only once the list names it,
so the read of the channel's members (`acl_state`: `ok`, `unread` or
`members_over_limit`) reaches only a caller shown the channel in full. The follow item,
and the follow block's patterns and channel names, of a source of private channels go to
a namespace admin alone; a member of one of its channels gets the counts. The audit row
of an add or an update, which every viewer of the namespace reads, names that follow
item, and each channel item of a mirrored source, only by its type
(`source_items_view.audit_items`).

A tracker source's team is a container too, judged by the same rule, its fields'
allow-list `listing_visibility.TEAM_NAME_ONLY_FIELDS` (id, key, name, status, whether it
is private, listing state and withheld count): every team of a source in the mirror is
private, counted from the catalogue's `team:<id>` rows, which group a tracker issue's
copies by their `source_container`; on another source a private team it withholds, or
one the key's account no longer sees (`linear.team_held`), is private, shown by name to a
namespace admin, and every other team shows to every reader, counted as the source's last
turn counted it. A team item is projected as its team is; on a source in the mirror one
whose team no state names, before the first turn or when the mirror's state row cannot be
read, is projected as a private team whose copies admit no one. The mirror's state rows of a
page's tracker sources are read in one statement. The catalogue's team items take the same
privacy and tags that reach their issues' copies. The audit row of an add or an update names
each team item of a source in the mirror only by its type, and the row of an update that
leaves a source with project items alone names the team items it removed the same way.

The counts are the catalogue's count rows: a namespace-wide source's from the namespace, a
mirrored source's from its mirror, read once per answer after the request's mirror plan is
prepared, which marks the request, only for a source the plan binds, in the private
scope, each access list judged by `ReadPlan.admits`; the mirror's rows are
read as the catalogue reads them (`catalog.read_mirrored`), and the answer's later
statements keep its op's query tag. A listing past `knowledge_source_acl_stale_seconds`
binds no source, so its copies admit nobody and the channel's `listing_state` reads
`stale`. A count that cannot be read, or an access list the plan fails to judge, admits
nobody and counts nothing (`container_counts_unread`). A mirrored source's state that
cannot be read fails no answer: its channels show as its items name them, with no
followed channel (`container_state_unread`). With sign-in off no list admits anyone and
the grant check passes any role: every caller reads a namespace-read source of private
channels as its administrator, as the update that confirms a waiting channel and the work
list that names it do, and no caller is an administrator of a mirrored source (exception
3), whose private channels are hidden. A request narrowed to an audience has no
administrator: an update answers a chat source's channels and items as a list does, as to
a reader who is no administrator, a confirmation names in `confirmed` and
`proposed_channels` the channels that view shows, its audit row names no other channel,
and a refusal of the update names a channel only by the id the call sent; an update of a
tracker source in the mirror answers no team item in `items`, `added` or `removed`, and
its audit row names none; an update of a tracker source with member access or of a
recording source in the mirror answers an empty `probe`, and an update of a recording
source names in `config` only the people the call sent
([reading for an audience](sharing.md#reading-for-an-audience)). An agent that calls these
ops through `loom_op` gets the answer the same caller gets over HTTP: the handlers apply
the view, and the transport adds and removes nothing. A check, a rotation of the
credential and an add of a source are refused under a request narrowed to an audience, 403
`audience_unsupported`: the transports' read-scope step refuses them, and no handler runs.

### The mirror

A mirrored document is not stored in the source's namespace but in that namespace's mirror:
a namespace named `acl-<24 random hex>`, made under the namespace's source lease with its
first mirrored source and recorded in `loom.knowledge_mirrors` (org, namespace, mirror). The
gate admits no token to a name of that form (`acl-[0-9a-f]{24}`): `check_authorized` and
`CachedGate` refuse the name before any other rule, the auth-off return included, and
`namespace.register` and `namespace.restore` refuse the form. `erasure.request` and
`erasure.export` refuse an `acl-` name in their scope for every caller, a platform admin
included, with auth on or off: a mirror goes with its namespace. So no token searches,
reads, exports or erases a mirror by name, and the threat model's rows hold for every token.
A platform admin's `audit.mirror_purges` that names a namespace reaches the
`knowledge.document.purged` rows of every mirror the namespace has had, a forgotten one
included, each answered under the namespace with `mirror: true`, never under the mirror's
name. A row names its document by a keyed hash of its address bound to the mirror
(`address_hmac`), its cause and the pass that purged it (an erasure's id), and the op's
`document` takes each address a stored address (it ends in `#<source id>`) may name with
that id, and each address any other value may name with the id of every source of the
namespace of the link's kind (of every source for a value of no source kind's link form),
active or removed, hashing each form in each of those mirrors (no link finds a worker
source's copy, stored at an address the server builds), so an operator can take the
documents an erasure purged in a mirror out of backups and snapshots kept outside Loom.
Every other caller, and every caller with auth off, is refused the op with the same 403
whatever the namespace. A mirror has no directory row and appears in no namespace listing or
usage view; a deleted name keeps its mirror and counts as in use (`namespace_census.in_use`,
with the same code as any other reason, whatever the mirror holds) until a namespace
erasure, or the mirror-erase command, writes its `loom.knowledge_mirrors` row `deleted`. A
namespace erasure does that last, after the mirror's rows (the row holds names only), so an
erased name can be registered again and gets a new mirror. An erasure of a name that has
ever had a mirror covers every mirror it had, a new owner's erasure included, since the
registry keeps them. The migration that enables the refusal first looks for namespaces of
the reserved form, registered or holding rows, and refuses to run, naming them, if it finds
any.

A `recording` source whose audience is each meeting's attendees writes into the mirror
too. Its turn runs there under the mirror's worker identity, its own state is kept under
the mirror by source id with the stamp of its last complete listing, which an `ids`
scope lists from, and the namespace row holds only its request and its walk's progress.
Each copy is stored at the meeting's address followed by `#<source id>` (`mirror_uri`),
so two such sources of one namespace keep their own copy of a meeting, and its list names
the host, the participants with an email and the source's groups. The meeting store
reports no group membership, so a group admits its members only through the org identity
source, once the source declares `group_evidence: org`, and nobody otherwise. A list's
emails stay the meeting's attendees once read, and its groups are the one part that can
go stale: every turn that opens the meeting store on the source's credential first brings
each stored copy's groups to the source's, a batch at a time as the folder turn rewrites a
list, then records the
listing row with its start, a turn cut short after that included. A list left unwritten
or a publication owed holds the row back, and the note that says why comes ahead of the
turn's error and its other notes (after the marks and held-back counts a turn with no
error shows first). The source's own state keeps a digest of the groups the last
rewrite of every list left, and a turn whose groups match it records the row without
reading a list: every copy, those it wrote included, names them already. A turn whose
groups do not match clears the digest before it writes a copy. A turn whose credential
the store refuses, or whose account is over the user bound, records none: either stops
the source until an admin acts, and its copies lapse with it.

A [permission list](#the-permission-list) is stored only in a mirror: in any other
namespace every reader of the namespace would read the document. The row builder
(`build_document_row`) refuses a row that carries a list outside a mirror with 422
`VALIDATION_FAILED`, `reason: access_list_not_in_mirror`, before either authority's
store is written, and `loom.documents` holds the same rule as its CHECK constraint
`access_list_in_mirror_only`, so the store refuses any other insert of one (code 469).
Only a mirrored source's turn writes a list, into its mirror, so no writer of this build
or the one before it meets either refusal. The migration that adds the constraint first
looks for live documents that hold a list outside a mirror and refuses to run, naming
each namespace and its count. A CHECK constraint holds for inserts alone, so a mutation
is not checked, and only a backup taken before the constraint can hold such a list.
`dev/restore_loom.py` loads each table through a staging copy of the target's own table,
so restoring that backup into a database `loom migrate` prepared, the live one included,
stops at `documents`, the first table it loads: the staging insert fails with code 469
and nothing is attached. Restored into a new database, whose tables it makes from the
backup's recorded `CREATE` statements, the rows land, as they do with a native `RESTORE`
of the whole database, which brings back its migration ledger from before the
constraint; either way the next `loom migrate` meets `no_ordinary_access_lists`
([backup and recovery](../operations/backup-and-recovery.md#the-portable-dump) has the
steps). Under the Postgres authority, a head committed with such a list before the
constraint fails its delivery on it and is parked with the code, as any row ClickHouse
refuses is.

A knowledge read taught the mirror adds a leg over the namespace's mirror, with the
check below, while the namespace's source list holds an active mirrored source (a fact
that list shows every viewer); a mirror with no active mirrored source in that list runs
no leg. Every other read path reads the namespace and finds nothing of the mirror. So a
new op, a context-pack leg or an export that nobody taught the check shows no mirrored
document; an N-1 replica has no mirror leg, and the rollback procedure keeps it off a
mirror that holds rows. A permission column on `loom.documents` read by every path would
make the opposite the default; [sharing](sharing.md#alternatives-not-taken) rejected
that for collections, since one missed path leaks. A speaker preview is such a path: it
reads no mirror, and names each mirrored Google Drive source as a line of what it could
not check ([speaker erasure](speaker-erasure.md#what-could-not-be-checked)).

Search discovers chunk keys and scores without returning chunk text. Each leg checks
candidates in batches of at most 64 until its admitted pool fills or its stream ends;
denied candidates consume no pool position or fusion rank. Content reads bind the
exact admitted namespace, address, chunk index, version and revision under the requested
embedding model. A missing key is omitted without substituting a later version. A copy's
chunks are admitted by its document's revision under both authorities: a chunk of another
revision holds that revision's text, written with the list it held, and is never served.
Under the Postgres authority the head says which chunks of its revision it serves, as for
every document ([knowledge search](storage-authority.md#knowledge-search)): those of the
version it records while it records that revision's chunks, every live one otherwise (a
head `loom authority migrate` copied, one a reconcile moved onto ClickHouse's row, or one
whose revision an older build numbered), as the ClickHouse authority serves a copy's.
Either way the copy's current list admits them. Such a head also serves the chunks a
refused write of its revision left live under its own list, until the source's next write
that inserts chunks, as the ClickHouse authority serves them: only writes that take no
source claim number one revision twice, and the refused one's chunks hold the text and
list it fetched.
Duplicate or unexpected rows discard all mirrored legs. Permissions are checked again
after content is fetched. Listing evidence and any group membership relied on must
still be fresh before the content leaves the checked leg. Independent email, owner, domain or public grants
can admit a document whose group evidence expired.

A marked private-first search gathers both possible passes from its authorized
namespace list and visibility settings before choosing which to return. It refreshes
all retained mirror permissions and reranks before applying the first-pass similarity
threshold. A provisional private hit that loses permission therefore cannot suppress
the public fallback. No reranking provider receives the provisional pools.

- **Legs with the check:** `knowledge.search`, `get`, `outline`, `list`, `download`,
  `synthesize`, `knowledge.inspect` (titles), `knowledge.source.inspect` (a mirrored
  source's documents), the `search.query` knowledge and repository-docs legs,
  `code.context_pack`'s docs section, `context.pack`, `memory.stack`, `memory.ask` and the
  assistant (which calls the same handlers under its answer token, delegated from the
  caller's). A `get`, `outline` or `download` of a mirrored address the reader may not
  see answers `found=false`, as for an absent one.
- **Nothing to read:** decision mining and dataset extraction skip mirrored documents,
  since a decision row is a memory every reader of the namespace reads and a dataset is
  read by `knowledge.query` without the check.
- **A request that touches a mirror is marked.** Nothing a marked request writes outside
  the mirror depends on what the mirror holds, except as exception 2 and the costs
  below allow: no cache shared across readers (the repository-docs listing cache,
  `memory.ask`'s precedents, the provider response and embedding caches) is read or
  written with text a mirror leg gave, and no field or row of its `agent_events`,
  trace, exposure, metric or span records, of recall credit (no mirror read writes
  to `loom.memory_usage_events`), nor a generation's captured text, depends on the
  mirror. Every request that runs a mirror leg is marked, whether or not anything
  was admitted, since marking on admission would tell existence. A count of the
  copies a call's per-item scope leaves out reads the mirror and is no mirror leg:
  it serves no copy, counts only copies the caller's own check admits, runs as
  private work, and its number reaches the answer's `applied` entry alone, so it
  leaves the request unmarked whatever the mirror holds
  ([which reads serve per-item content](access-lists.md#which-reads-serve-per-item-content)).
  Nor is the check of a row's per-item entries for a request that answers with no row
  another writer drew from a copy (`include_per_item: "own"` or `false`, the scope a
  read that counts binds included, `PerItemScope.checks_rows`): it serves no copy, runs
  as private work, and decides only which rows the caller wrote are served and which
  rows are counted, so it leaves the request unmarked too. A plan for that check that
  cannot be prepared marks the request all the same, and a check whose read fails admits
  nothing. A call addressed by a row's id that answers as for an id no namespace holds
  serves no row, so the marks set since its lookup by the id began are dropped and its
  answer carries the flag only for a mark set before that lookup
  ([which reads](access-lists.md#which-reads-serve-per-item-content)). The costs are
  accepted:
  - `knowledge.reads` names no address a marked request read, a namespace document's
    included;
  - every marked knowledge read drops out of `cost.summary` by `user_id`, `operation`
    and `agent`;
  - what a marked request read in a mirror is credited no recall, so the usage signals
    (`recall_count`, `last_recalled_at`, the usage totals) leave it out, while the other
    memory rows its searches served are credited as an unmarked search's are;
  - a `memory.ask` whose knowledge read marks the request (it runs a mirror leg, or its
    plan could not be read) writes no `used_cited` credit and no `contradicted` event,
    for its namespace's own rows too, and runs no deferred consistency judge;
  - a marked request's exposure rows name none of what it read in a mirror: they hold
    the other keys it served, and a request that served no other key files none. A
    `memory.list` page that folds per-item decisions in holds at most `limit` rows
    across the collection and its mirror, so which of the collection's rows its exposure
    row names, and the `acted` credits the usage fold derives from that row, depend on
    the decisions it folds in;
  - a marked request, and a call made inside one, records no
    [knowledge-gap miss](knowledge-gaps.md#recording-misses), so the gaps of a namespace
    with an active mirrored source form from the `memory.search` calls a caller invokes;
  - the assistant's support check reads a marked call as unknown, so a memory it cites
    from one gets the reason that the check could not run (`unchecked`), not
    `unsupported`;
  - the assistant's step list cannot say a marked tool call failed;
  - every session whose request runs a mirror leg is flagged, and a prompt-recall
    `context.pack` that sends `include_per_item: true` runs one, so while a namespace
    lists an active mirrored source every Loom hook of a session over it stops after
    that recall, reads included, and a browser that has shown a flagged answer in the
    dashboard sends no `ui.vitals` ([the session rule](#the-session-rule)). A pack that
    does not send it serves no mirrored passage and only counts them, so it flags no
    session and the hooks go on.

  The assistant front end's token record of a marked answer is a spend row under
  exception 2 that only the deployment's operator reads; the conversation itself lives
  with the caller (the dashboard's browser storage, or the message list an SDK or HTTP
  caller sends).

- **The flag.** The answer of every marked request carries `mirrored: true` as its first
  field or line, whether or not anything was admitted, for the same reason as the mark,
  and each admitted item carries it again, so a truncated copy still carries it. Every
  assistant answer whose [answer set](answer-sets.md) holds a namespace with an active
  mirrored source (the `assistant.ask` op and the chat route,
  `POST /v1/assistant/chat/completions`, which carries the flag in its stream's first
  event or its response's first field) is marked and flagged, since its answer is model
  text written from tool results and need not carry the field the tools answered. An
  answer under a narrowed audience is marked and flagged too, and reads only the copies
  an [audience admission](security.md#per-item-content-under-an-audience-bound-to-a-bot)
  admits. A memory read that serves a kept or labelled row another principal drew from
  such documents is marked and flagged as well, at the head of its answer only ([which
  reads](access-lists.md#which-reads-serve-per-item-content)).
  While the session refusal holds, from the first time
  `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is set until the latch is cleared, whether or
  not the setting is on, both transports refuse every session-content op of a client
  that does not declare that it honours the flag, with 409
  `SESSION_PROTECTION_REQUIRED` before the op runs ([the refusal](#the-session-rule);
  `gates.session_content`, `session_admission.require`). Two legs with the check are
  session-content ops, `knowledge.search` and `context.pack`, so such a client reads
  nothing through them. Every other stored mirror leg answers any signed-in client and
  flags the answer, whether it declares or not: the other legs with the check above, and
  the reads that count a source's copies in the mirror for an administrator (the
  `reads_as` and `group_evidence: org` dry runs of `knowledge.source.update`, and
  `knowledge.source.worker_assign_preview`). The legs themselves ask for the declaration
  only of an assistant answer token (`source_access._reads_mirrors`).
  Three more reads answer a client that does not declare no mirrored text:
  - a live search of the caller's connected sources, which `search.query` answers
    `not_declared` (`live_search._refusal`); on `knowledge.search` the 409 comes first;
  - `knowledge.source.live` and the source worker setup operations
    (`knowledge.source.worker_profiles`, `worker_approve`, `worker_accounts`,
    `worker_enroll`, `worker_preview`, `worker_register`, `worker_resources`,
    `worker_capabilities`, `worker_link`, `worker_unlink` and `worker_disconnect`),
    which answer `denied` (`mcp_worker_protected`, `mcp_worker_approval`);
  - the assistant, whose answer token reads mirrors only when its caller declared
    (`server/assistant/app/runtime.py`).

  The refusal keeps a client that does not declare from passing on by itself what it
  read; what its agent chooses to write is that reader's own write ([threat
  model](#threat-model)). The declaration is a promise that text of a private source
  reaches nothing the client sends later on its own, so each client declares only where
  that holds:
  - The `loom` commands of the server package declare when standard output is a terminal
    and the command does not run as a workload agent (`LOOM_CLIENT_ID` with a workload
    token): a person reads the output and the process ends with nothing left to send. A
    host that sets `LOOM_SESSION_PROTECTION` decides instead: `v1` declares, with output
    piped too, and any other non-empty value does not, at a terminal too. Without the
    variable, piped or redirected output does not declare, whatever standard error and
    standard input are. `ingest-transcript` and `import-recall` send no declaration: a
    transcript on a disk can be of a session that was flagged, which automatic capture
    leaves out. `import-native-memory` reads the session ledger through the same reader as
    `ingest-transcript`, with no declaration. `reextract`, which replays stored turns,
    sends none either and is refused wherever mirrored sources are on; `import-brain`
    sends none, and its ops carry no session content. `import` follows the rule: it sends
    the bundle its caller named and, with `--prune`, the keys and versions of the copies
    and links it removes; its reads serve no mirrored text. A bundle from a Loom that took
    a flagged session's transcript can hold its text, which is its exporter's choice to
    pass on. `memory-search` and `export` follow the rule too: the first prints its answer
    and ends, and the reads of the second serve no mirrored text.
  - The dashboard declares on every request. A browser profile that has shown a flagged
    answer sends no `ui.vitals`, in any tab and for anyone who signs in, until its site
    data is cleared.
  - The `loom` commands of the SDK (`loom call` and the others that call the server)
    follow the same rule as the server package's, and a command that declares holds a
    capsule in a private temporary directory until it ends. `loom call --list` sends no
    declaration: it reads the public operation list.
  - The Python and TypeScript SDKs declare when the app passes the option
    (`declare_session_protection`, `declareSessionProtection`) with the capsule that
    stops automatic capture once an answer is flagged; the option without a capsule is
    refused when the client is built, and a capsule alone sends no declaration. The Go
    client declares when the application sets `Config.DeclareSessionProtection` with a
    `Config.SessionProtection` store; a store alone sends no declaration, and the
    declaration without a store is refused before any request. The Ruby client declares
    when the application passes `declare_session_protection: true` to `Client.new` with a
    `session_protection:` store; a store alone sends no declaration, and the option
    without a store raises `ArgumentError` when the client is built. The Rust client
    declares when the application calls `declare_session_protection(true)` on the
    builder with a `session_protection` store; a store alone sends no declaration, and
    the declaration without a store fails `build`. The Java client declares when the
    application calls `declareSessionProtection(true)` on the builder with a
    `sessionProtection` store; a store alone sends no declaration, the declaration
    without a store throws when the client is built, and its chat memory's writes stop
    once the store reads protected. The .NET client declares when the application sets
    `DeclareSessionProtection` with a `SessionProtection` store in `LoomClientOptions`;
    a store alone sends no declaration, and the declaration without a store throws when
    the client is built.
  - The plugins' hooks send no declaration.
  - The assistant's answer token declares the flag only when its caller's request did: a
    caller that does not declare gets no mirrored text through the assistant, and the
    assistant writes nothing from that turn into anything it shares.

- **The session rule** keeps a session that saw a mirrored answer from sending it on
  ([the session rule](#the-session-rule)).
- **The sync and the workers write nothing outside the mirror.** The mirrored sync's
  spend charges no namespace's cap, and
  `LOOM_KNOWLEDGE_SOURCE_MIRROR_DOCUMENTS_PER_PASS` bounds it. A mirrored source's sync
  state, the sync's audit rows, error text and per-file wait state are filed under the
  mirror's namespace and go with it when it is erased; whatever of a mirror leaves it (a
  source's status, a worker's pass notes, logs, spans and metrics, the extractor
  service's logs and traces) carries codes only (exceptions 3 and 4 apart).
  Worker pass summaries exclude mirrored turns' completed-source counts, document
  figures and cut flags. A failed mirrored turn contributes only `SYNC_FAILED` and
  counts as failed in the pass's per-org tally of turns, for every cause, a refused
  credential included, but one: a worker copy's turn whose owner disconnected the worker
  account is left out of the tally and of the errors
  ([stored copies and refresh](mcp-source-worker-boundary.md#stored-copies-and-refresh));
  returned turn details remain private. `ops.incidents`'
  `sources` counts no mirrored source. Mirrored per-file failures emit no log record,
  since the number of records would disclose a document figure.
  A sync turn enters its private diagnostic scope before taking its source lease or
  listing files; retirement enters it before reading its queue. That scope suppresses
  client and provider instrumentation, database
  work figures, shared metric calls and log records, including their volume. Provider
  health and embedding caches receive no private contribution. The extractor receives
  a generic filename; its service emits no per-request access, stderr or fault logs.
  A pass that touched private work records codes without duration, outcome figures or
  failure counters, including when invoked from the CLI. Its retry history cannot
  advance a later ordinary pass's diagnostic streak. Ordinary work keeps its own cost
  accumulator; private spend is written directly under the mirror, without entering
  the shared event queue or its statistics. The turn backfill maps a mirrored source's
  Meet exports inside its private scope and files its state under the mirror; its pass
  counts (`turn`, `marker`, `section`, `pending`) and logs carry no mirror's figure, and
  source details and `knowledge.source.inspect` answer no counts for a mirrored source.
  A search's live permission recheck (`recheck_permissions`) makes no metric call; its
  `live.leg` audit rows are filed under the copy's mirror, and the gauge behind
  `LoomPermissionRecheckFailing`, read on the supervisor lease holder, takes from them
  only the share of failed rechecks by source kind, for a kind with at least 20 rechecks
  in its 15 minutes, never a volume or an id.
- **No scope reaches a mirror.** Every statement a request runs that reads a table
  holding mirror rows other than by a namespace the caller names leaves out the
  `acl-[0-9a-f]{24}` form; the workers named here are the exception, since they must
  reach the mirror's rows. `resolve_org_scope` (its auth-off filter included),
  `every_namespace_scope` and `rollup_member_namespaces` (`server/auth/context.py`)
  leave it out for a request's caller; the sync, the erasure saga, the mirror-erase
  command (which finds mirrors by the `acl-` form in every store, not only by their
  registry rows, so a restore that loses a `loom.knowledge_mirrors` row orphans
  nothing), the maintenance workers (reindex and embedding-model rebuilds, tier and
  retention moves, the blob and originals sweeps, which keep a mirror's rows
  referenced), and `discussion_turn_backfill`, which maps a mirrored Meet export from
  its stored text, reach a mirror through the stores, never the gate, under the rule of
  the bullet "the sync and the workers write nothing outside the mirror". Every
  `sql_v1_` view (each replaced by a migration), the analytics export's statements and
  the org-wide reads of `erasure.export` (`Shown.clause` carries the form) and of a
  `user_id` erasure's steps and census leave it out too; a saga whose scope holds only
  `acl-` names is found by no caller; every scope a saga answers, and every audit row a
  saga writes, leaves `acl-` names out; so
  `audit.list`, the insights, usage and cost reads, the SQL surface and a person's
  export name no mirror. `check_authorized` refuses the form before its auth-off return,
  so no id-addressed check (`row_reach`) or `audit.list` of a named namespace opens one.
  The deployment-wide admin reads (`/v1/admin/`, outside the gate) leave a mirror's
  ledger rows out whole: until the fold below carries a marked request's spend, a
  mirror's spend is in no fleet or consumer total.
- **Private events have separate physical storage.** Ordinary events stay in
  `agent_events`; marked requests (a source worker's calls of a per-item source's turn
  among them), mirror workers, and the decision mining worker's runs and the
  re-derivation worker's calls booked to a per-item source, each a marked row in the
  namespace it books to, write `agent_events_private`. The ordinary table's CHECK
  excludes marked rows and mirror namespaces. Analysts read ordinary events through a
  signed, namespace-scoped view. Their grants cover neither physical event table, so its
  storage metadata is also private.
  `loom ch-setup --apply-analyst-sql` verifies the native policy definitions in
  Loom's database before granting access to the views.
- **Private event reads are folded and masked.** The analytics export and
  `sql_v1_usage_daily` union both stores and fold marked spend into a namespace/day row
  with agent and operation `-`. `sql_v1_agent_events` and the signed
  `analysis_agent_events` view mask every field that can depend on an admitted item
  before predicates run: model, tokens, cost, work, `llm_calls`, success, error code
  and status class, and the view's `returned_items` and `error_class`, which it computes
  from the masked argument map and which read NULL and '' on a marked row; the view's
  `mirror_marked` names the row as marked. Trusted budget and history-policy reads cover
  both streams too.
  User erasure scrubs both stores under `agent_events.scrub`; the private store has
  the ordinary ledger's retention and tiering policy. The
  [storage cutover](rolling-upgrades.md#analyst-event-storage-cutover) preserves
  ordinary analysis across builds. The [assistant boundary](assistant.md) describes
  the view and key-hiding requirements. Exception 2 accepts this fold beside
  `cost.summary`'s.

History predicates cannot use a marked call's outcome or projected arguments. A
potentially matching marked event in a rule's identity, operation and time scope makes
that leaf unknown before success or argument filters run. This includes an unresolved
argument reference and a negated condition. Breadth rules check marked participation
because a marked read's exposure rows name none of what it read in a mirror, and a
read that served no other key files none: a leaf keyed by `actor` under the same
principal pin, and a leaf keyed by agent, user or session under the label the judged
call's exposure rows carry and the label its ledger row is filed under. The compiler
reads coarse participation and the ordinary aggregate in one statement. Protected
unknown carries one fixed reason and no count or timestamp; every affected enforcing
operation refuses, reads included. Shadow rules retain their non-enforcing behavior.
`policy.check` uses the same protected-history decision. Ordinary trace-backend errors
keep their existing read-availability policy.

A checked answer retains its access proofs through required policy witnesses and
other work that must finish before publication. All provider work for its complete
ordinary alternative finishes before cost and event snapshots. After required tail
work, publication renews the exact private dependencies of the already selected frame
and checks every retained deadline after the last renewal await. This boundary does
not render, rerank, call a provider or choose an ordinary alternative. A lost proof
refuses the whole frame; removing a citation from private prose is insufficient.
After awaiting the response headers, publication renews access again before sending
the body. A checked-proof or publication failure after headers aborts with a constant
failure and sends no unchecked body. Discarded candidate widths and optional sections
retain no publication guard; returned metadata, counts and cursor lookahead retain
their contributing proofs. A raw download owns the same required marked accounting
attempt as a registered operation. Cancellation and disconnects still propagate
through owned cleanup. These checks end at the server's response-send boundary.

The assistant's incremental stream has a terminal accounting boundary because final
usage is unavailable before its early text. Its server-owned first event is
`data: {"mirrored":true}` when marked. Partial text remains provisional until the
response closes and joins its producers, captures final usage and confirms its
required private cost row before `[DONE]` or a terminal error. Disconnect cleanup
retains and joins that required delivery. Whole answers and checked source frames
keep the accounting-before-publication boundary above. The answer token's distinct
`answer_mirrors` bit fixes mirror admission before model work, so a source activated
during a negative answer cannot introduce an unmarked tool leg. Missing admission is
false; ordinary delegation drops it. See the
[assistant boundary](assistant.md#each-callers-own-identity).

A multi-entry MCP batch refuses every response-bearing marked entry with the same
instruction to send it individually, including denied and empty entries. Notifications
remain silent. It discards each marked entry's complete frame before buffering it or
awaiting another entry. A source worker's calls of a turn are refused there before they
run, with the same instruction (`Operation.retains_no_payload`, `Operation.sent_alone`):
any of them may be marked once it proves a per-item source's turn, and a write that had
landed would be written again by the call sent alone. Single calls and one-entry arrays
retain checked reads. Each entry gets fresh local state before routing or screening; the
enclosing HTTP request keeps a monotonic mark through later ordinary entries, streaming
and cleanup. Middleware task boundaries do not clear that owner.

A mirrored source's documents are never kept past it: `remove` retires every one it owns,
or removes them for good with `delete_documents`, and so do a disconnect, a SCIM deactivation, the owner
check and every retirement of a namespace's sources. Each of them marks the source
inactive (in the request, or in the turn for the owner check) and leaves the deleting to
the sync worker, so no request's work depends on how much the mirror holds. The worker
retires a stopped source's documents by its `source-id:` tag outside the content bound,
with a per-pass bound of its own, so a large removal does not stall other sources'
content. In a mirror, ownership and every per-source document read go by the
`source-id:<id>` tag, not by name. The retention overrides give each mirror its
namespace's `retention_days` and `warm_days`.

Stopped-source deletion has a durable source-id queue in `code_index_state`, with keys
`knowledge_source_retire:<source id>`. An entry is filed under the source's home: its
mirror, or the namespace itself for a source assigned to a worker subject, whose copies
live there. A queue row contains only the original namespace, source name, kind and
registration id, the reason and the time it was queued. The request writes it under
the sources lease before inactivating the source. A replacement registration of a
mirrored source can reuse the name while the old queue row and copies remain; cleanup
uses the row's mirror and source-id ownership, independently of the current mirror
registry.

The `knowledge_source_retire` worker runs even with authentication or syncing off. It
shares the sync cadence, with its own deadline, cursor and
`LOOM_KNOWLEDGE_SOURCE_RETIRE_DOCUMENTS_PER_PASS` bound. Its cursor contains registration
metadata only. A queued source still active under the same id is left alone, so a crash
between enqueue and inactivation deletes nothing. Completion requires both no live owned
documents and no pending or parked publication while holding the source's turn lease;
an assigned source's entry completes by its own rule
([removing an assigned source](#removing-an-assigned-source)). Clearing the queue writes
an empty version row; erasure removes it with its home's other state. Cleanup exports no
document counts or cut flags.

Under the Postgres authority the queue is Postgres `knowledge_source_retirements`, one row
per entry keyed by its home, the row's namespace, and its source id, and a cleared entry is
deleted. A removal, a namespace going away and an inactive owner write the entry and the
source's inactive row in one transaction, so neither commits without the other. The worker
walks the rows in the ClickHouse walk's order, by source id and then the SHA-256 of the org,
on an index that leads with both, and keeps the same cursor. The first boot copies the
pending entries there (`heads_copied:knowledge_source_retirements`).

A namespace source and a mirrored source that reach the same file own two documents, one
in the namespace and one in its mirror. The namespace copy is readable by every reader,
because an admin registered a source that makes it so; every leg answers the address
once, dropping duplicates after the check. When both copies matched and the reader may
see the namespace copy, the hit is the namespace copy's, with its own chunks and scores
and no item flag. When only a mirror copy the reader is admitted to matched, the hit is
that copy's, with the item flag. Otherwise the mirror copy is dropped.

### The session rule

A session-content op records a session's text, or a figure derived from it, that a hook
or client sends without the agent choosing it; an op the agent calls with text it chose
is the reader's own write. Each op declares
its class in the op registry (`server/operations/registry.py`), and an op both a hook
and an agent call is session content. They include `conversation.append` (which the
CLI's `ingest-transcript` calls), `conversation.save_message`, the `title` and
`metadata` of `conversation.create` and `conversation.update`,
`memory.set_from_messages`, `session.brief_save`, `observe.record`,
`observe.crystallize`, `working_memory.set`, `working_memory.append`, `run.begin`,
`run.complete`, `decision.record`, `code.outcome`, `cost.record_turns` and `ui.vitals`, and every read a
hook sends with a session's prompt, files or transcript (`context.pack`, `code.search`,
`code.impact`, `memory.for_file`, `namespace.validate`). Framework callbacks also send
the latest user message through `memory.search` and persist conversation items through
`memory.set`, so both are session content. Its coalesced delivery through
`memory.bulk_set` has the same class. Automatic tool interception also sends
`code.test_gate`, `code.symbol`, `code.outline`, `code.enclosing` and
`tracker.duplicate_check` with session-derived inputs. A field can carry the class alone:
`code.callers`, `code.callees`, `code.verify_citations` and `code.review_brief` are session
content only in a call that sends a checkout's edited files (`session_content_fields`).
The rule decides; the registry's classes and a test over what the shipped hooks send pin
the full set.

Once a session has seen the flag, no Loom hook sends any op from it, reads included, and
no client sends a session-content op on its own; the calls the agent makes go on,
dual-use ops (`code.search`, `context.pack`) included. A session is also flagged when a
subagent or a child process it started saw the flag: the child records it in the session
state it shares with the parent, which the parent's hooks read, since the child's final
text, reworded, need not carry `mirrored: true`. A session resumed, forked or compacted
from a flagged one is flagged, and so is one started from a flagged session's process
(`claude -p` or `codex exec` run through its shell): the CLI and the hooks set an
inherited marker in the environment and read it, and keep the flag in the session's own
state beside what they keep for resume and fork. A worker an orchestrator starts outside
that process tree (through `tmux`, `ssh` or a job queue) inherits nothing; what its own
session records is the orchestrating agent's choice, out of scope ([threat
model](#threat-model)). The CLI's `ingest-transcript` posts stored session text and
sends no declaration, at a terminal too, so it is refused wherever mirrored sources are
on.

The refusal: from the first time `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is set or a
mirror is registered, whichever comes first, until the setting is off again and the
mirror-erase command has run, every session-content op refuses a client that does not
declare the flag, in every org, whatever mix of clients and tokens
a session runs (a process with the switch off sees the row written or deleted within 5
seconds, below); the declaration is the client's promise, carried by the transport and
never by an op argument a model fills in. The exact transport declaration is one
`X-Loom-Session-Protection: v1` header; missing, repeated or unknown values declare
nothing. An assistant answer token carries its caller's declaration in the Boolean
`session_protection` claim the bridge fixes at delegation. An answer or its descendant
cannot replace that claim with its own header, and ordinary delegation does not inherit
the claim. A client that does not make
it (a third-party MCP client connected straight to Loom) is refused like any other. The
condition is the one row of `loom.knowledge_mirror_latch` (under the Postgres authority,
its Postgres row, [below](#the-latch-under-the-postgres-authority)) or the process's own
switch: a process refuses while its switch is on, row or no row, and writes the row whenever
it reads the switch on and finds it absent, so neither a lost write nor a restore of a copy
without it lifts the refusal. Only the mirror-erase command clears the latch: under the
ClickHouse authority it deletes the row, and under the Postgres authority it sets `set_at`
to NULL and keeps the row. It runs last, once no namespace of the `acl-` form holds rows in
any store, and it refuses while any live process reports the switch on. The check fails
closed: a process that cannot read the row refuses within 5 seconds of its last read of it
(below). Since the refusal lifts only once the mirror-erase command has run, it says
nothing of when another org's mirrors went.

A process with the switch on confirms durable protection before startup can admit clients
or start workers. Its existing instance heartbeat reasserts that state, so a lost row is
repaired without waiting for a session-content call. A new mirror is registered 5 seconds
after a fresh proof set the latch (`mirrors.ensure_mirror`), each turn that writes a live
mirror sets it too, reusing a kept answer for 5 seconds, and a process with the switch off
sets it at startup while the registry names a live mirror
(`session_admission.latch_at_boot`, `mirrors.any_registered`), which covers a mirror an
earlier build made without it, or whose latch a restore took back; its heartbeat reads no
mirror. Startup reads the registry alone, never the documents: a Postgres restore that
takes back both the latch and the registry rows written after its point leaves
ClickHouse holding those mirrors' documents, and
`loom reconcile --restored postgres --apply` sets the latch for them before any process
starts ([restoring one store](../operations/backup-and-recovery.md#restoring-one-store)).
Startup refuses an unconfirmed write. The common gate runs
after token verification and the early rate charge. HTTP checks once the body is parsed,
before the body is checked or validated;
MCP checks after resolving the operation and before
content validation, identity defaults, history, replay or implicit session runs. Its fixed `SESSION_PROTECTION_REQUIRED` refusal is HTTP 409 and is not
retryable without changing the client or completing the documented cleanup. It answers
a latch that was read as set, and a proof that failed in any way but those below. Under
the ClickHouse authority that is one that distrusts what it read (a wrong engine, a
changed Keeper identity, a nonce mismatch, a missing row), a statement that met its own
memory limit, and any other statement ClickHouse refused; under the Postgres authority, a
missing table, a statement Postgres refused (a data or privilege error) and a row of the
wrong shape. A request under an analyst identity or inside a coordination session is
refused this way in both.

A proof that ran past its 5-second deadline, or one of whose statements the store could
not answer, ended without a decision about the latch, whichever statement of the proof met
it. Under the ClickHouse authority that is what `retry_may_pass`
(`server/core/ch_errors.py`) names: ClickHouse not answering (a refused or dropped
connection, a statement past the client's deadline), ClickHouse in a state of its own that
clears by itself (short of the memory its queries share, at its limit of simultaneous
queries, Keeper unreachable or its session expired, a read-only table, an insert of
unknown status), or, for the latch write a process sends between its two sessions, every
pooled connection of the process in use. Under the Postgres authority it is Postgres
unavailable: a lost or refused connection, a retryable SQLSTATE (a statement timeout, a
read-only node), a server short of a resource or in recovery, or a standby wait cancelled
or failed. So did a proof under the ClickHouse authority whose coordination session ended
because the process's client reconnected while it ran (the next proof opens a session of
its own), and a request that waited 5 seconds from its arrival without an answer. The
gate refuses that request too, before the body is validated, with 503 `BACKEND_UNAVAILABLE`,
`Retry-After: 5` and `retryable: true`; over MCP it is a JSON-RPC error with the same
code and class. The answers differ because their remedies do: a 409 resent unchanged
cannot pass, while a store that is busy or does not answer recovers and the same request
can then be admitted. The
hint is the proof's own deadline, because a resend waits for a whole new proof. Neither
answer admits the request or is kept for a later one. Worker setup and a live source read,
which require the same protection inside their handlers, answer the 503 for the same
condition. A proof's stages are timed, whatever it decides: the wait for a proof slot, the
channel open and the statements are the `stage` of `loom.knowledge.session_proof.duration`
([telemetry](../features/observability/telemetry.md#session-protection)), recorded after
the decision, and a refusal's log line names the stage it ended in.

Requests that wait at the same time share one proof. A request joins the group whose
proof has not started, or starts one. A group's proof starts when it takes one of the
process's four proof slots (under the Postgres authority, its one proof connection), and
from then no request joins it: every statement of the proof that answers a request was
sent after that request arrived, so a latch set and acknowledged before the request
arrived is always read by that proof. Outside the window
below, a request that arrives after a proof started waits for the next one, and with no
request waiting no proof runs. Each request keeps 5 seconds of its own from its arrival,
which cover the wait for a slot and the proof; the proof has 5 seconds from its start. A
latch read as set answers every request of the group with the 409 and is final. After a
proof that reached no decision, or distrusted what it read, a request with time left
waits for one more proof, which also starts after it arrived, and takes that proof's
answer.

For each kind of proof, `enabled` or `ensure`, a process keeps the last answer a proof
decided, absent or set, the heartbeat's `ensure` included, with the arrival of the latest
request that proof was started for. A proof can decide after one that began later, so
which answer stays follows three cases:

- a `set` always replaces an absence, kept from the set's own arrival;
- an absence replaces a `set` only once the set's window has closed at the absence's
  arrival;
- otherwise the later arrival wins.

A `set` inside its window wins in either order, so the process fails closed. A request
that arrives within 5 seconds of the kept arrival takes the kept answer at once; any
other request waits for a proof as above, so a stalled proof delays only the requests it
was started for. An `ensure` proof answers only `set`, so `ensure` never takes an
absence. A refused proof is not kept.

Requests start a proof only when no kept answer covers them: after each expiry at most
one per proof slot and one waiting for a slot, more after a refusal, and for `ensure` one
more each time its latch write frees a slot. `loom.knowledge.session_proof.kept` counts
the requests that took the kept answer
([telemetry](../features/observability/telemetry.md#session-protection)). A process with
the switch on writes the latch for its requests only through those `ensure` proofs, and on
every heartbeat whatever it read. Under the ClickHouse authority a proof that reads the
latch absent sends five statements with two KeeperMap writes; under the Postgres authority
a proof is one Postgres read, or for `ensure` one transaction. The window bounds them per
process.

A latch another process sets is read by every request that arrives 5 seconds or more after
the write was acknowledged, and a latch the mirror-erase command deletes refuses for up to
5 seconds more. A new mirror is registered 5 seconds after a fresh proof set the latch
(`mirrors.ensure_mirror`), once every process's kept absence has expired, so the window
admits no session-content op of a client that does not declare protection beside a
mirror's registry row. The process that wrote the latch reads it set at once: its `ensure`
answers its `enabled` reads too. An undeclared session-content read admitted before the
mirror was registered, on an absence from a proof begun before the latch was set, and
still running when the mirror is written can return that mirror's copies; it gives that
client nothing a `knowledge.get` would not, which answers them with `mirrored: true`, and
every later session-content op from that client is refused. Beyond that, only a
lost row, or a restore of a copy without it, lets a process read an absence beside
mirrored content. A process with the switch on repairs the row at its startup and
heartbeat, any process at its startup while a mirror is live, and a process's requests and
the turns that write a mirror at most once in 5 seconds, so a repair by requests can come
up to 5 seconds after the first request that follows the loss. A process with the switch
off keeps an absence it read for up to 5 seconds after any repair. The window thus adds up
to 10 seconds to a repair by requests, and at most 5 seconds to a repair at startup or
heartbeat.

The proof runs in a task of its own that carries no request's context: no request's
traffic class, quota key or cancellation reaches it. A request that disconnects leaves
the proof to the others; a group whose requests have all left before its proof started
runs none, and a proof that has started finishes, answering nobody. A request under an
analyst identity, or inside a coordination session, is refused with the 409 before it
joins a group. A proof task that ends without a decision, as when the process disconnects
from ClickHouse, answers its requests the 503. Under the ClickHouse authority each
coordination session of a proof needs one of the four slots, so a process holds at most
four proof sessions at a time at any request rate: at most four `enabled` proofs, and
more `ensure` proofs only while some send their latch write, which holds no slot.
`loom.knowledge.session_proof.members` records the
requests each proof was started for that still waited when it decided ([why it drops while
traffic does not](../features/observability/telemetry.md#session-protection)).

Under the ClickHouse authority a proof holds a slot from the entry of each coordination
session to its exit. A group waits for a slot outside its proof's deadline and inside each
of its requests' own, so a request that gets no proof in time is refused with the 503
above. No other work holds
those slots: streamed reads, which keep theirs for as long as their clients read, the
request pool and the heartbeat each have a gate of their own
([the client's gates](clickhouse.md#statement-classes-deadlines-and-traffic-classes)).
Each statement of the session goes out on the session's own connection, with no
request-pool slot and no traffic-class settings, so a proof waits neither for a pool
full of slow reads nor behind reads of a higher traffic class. One read is the
exception: the first statement of the process to find the pending-migration set a
minute old, which may be a proof's, first reads the migration ledger through the
request pool. When that statement is a proof's, the read runs under no traffic class.
It waits up to `LOOM_CH_POOL_WAIT_MS` for a slot, inside the proof's deadline, and goes
on without the read when it gets none. A connection a proof returns is kept for the
next, up to four, and a process that never runs a proof opens none.

Under the ClickHouse authority the latch is one fixed `id = 0` KeeperMap row on the default
Keeper ensemble, with
`set_at` and no TTL, tenant identity or content. It is deployment protection, so tenant
erasure never removes it. A fresh negative check sends five statements in one checked
HTTP session under the service principal:

1. A read of the engines of the latch and lease tables, the Keeper client identity and
   the latch. It is the session's first statement, so it creates the session and names
   the server the proof runs on; every later statement requires that session. A latch it
   reads as set answers here, with this one statement.
2. An acknowledged nonempty strict write of a unique expiring lease key.
3. A read of the latch, ordered after that write, and of the key with its holder, its
   liveness and the server that wrote it.
4. The release of the key.
5. A read that finds the key gone and compares the Keeper client identity with the first
   statement's: the same live client wrote the key and read the latch.

Each read is one SELECT over one-row aggregates, and each KeeperMap read in it gets its
row by key. Setting the latch sends three: the first read, the latch write, and the first
read again in a second session, where the latch must read as set. Every proof SELECT
returns
its execution's server UUID, including an empty latch, and the barrier INSERT computes
the writer's UUID into its own lease row. The final exact holder and write UUID must
match. This matters because a retried initial HTTP session creation can leave the same
session name on two backends; the name alone does not pin execution. Query caches are
disabled within this protocol. Any missing metadata, changed identity, uncertain write,
expired nonce or cleanup failure refuses the negative decision. Only its exact own
lease is disposable; a cleanup fault leaves an expiring row and never admits a request.
A positive repair computes its fixed row key in the INSERT from a check of the writing
server's UUID against the validated backend. A differently routed write refuses; an
acknowledged strict insert or duplicate is followed by a fresh validated positive read.
A request takes the answer of a proof that started after it arrived, or of one that
started after a request that arrived less than 5 seconds before it ([the session
rule](#the-session-rule)). The named-session transport alone is not a Keeper proof.

Mirrored sources are off for a deployment until an operator turns them on, after every
Loom client and hook that sends session content honours the flag. Each pull request that
adds a mirror leg, writer, client or hook lists what it writes and tests each against
these rules.

#### The latch under the Postgres authority

Under the Postgres authority the latch is the one `id = 0` row of the Postgres table
`loom.knowledge_mirror_latch` (`server/knowledge/store/pg_mirror_latch.py`), and no proof
sends a ClickHouse statement. A missing row and a NULL `set_at` both read absent; an erase
clears `set_at` and keeps the row. A proof is one primary-key read. `ensure` is one
transaction that sets the row where it is absent and whose commit writes a logical message,
so it waits for the synchronous standbys whether or not it wrote: that is what confirms
durable protection here, since a row another commit left on the primary alone would be lost
by a failover. The window, the shared groups, the kept answers and the deadlines are the
ones above.

A proof waits for the process's one proof connection, a pooled connection beside
`LOOM_PG_POOL_MAX_SIZE` that no request takes ([connection
budget](../operations/postgres.md#connection-budget)): that wait is its gate, outside its
deadline and inside its requests', so proofs take the connection in turn and the requests
that arrive meanwhile join the one group that waits. A pool full of requests never refuses a
proof. While Postgres is unreachable, during a failover for example, every op the gate
covers answers the 503 above to a caller whose process must run a proof, the code-plane
reads that send no Postgres statement included
([failure](storage-authority.md#failure)); a declared caller with the switch off runs no
proof. Under the ClickHouse authority the same callers depend on Keeper instead, and an
unreachable Keeper refuses them with the same 503.

A deployment upgraded from 1.4, or moved from the ClickHouse authority, may hold the latch
set in its KeeperMap row, which no build writes or deletes under the Postgres authority. A
boot that finds the Postgres row's `keeper_copied_at` unset reads the KeeperMap latch once
by the five-statement proof above and records it with the marker in one statement, before
the process serves (`server/knowledge/app/latch_boot.py`); a marked boot sends nothing to
ClickHouse. An eraser sets the marker as it clears `set_at`, so no boot copies a KeeperMap
latch back over an erasure. A Postgres restore takes back a latch set after its point, which
no other store keeps: `loom reconcile --restored postgres --apply` sets it again while a
mirror is live (one in `loom.knowledge_mirrors` not written `deleted`) or ClickHouse holds a
document under a mirror's name, which the restore did not take back with the registry, and a
process with its switch on sets it again at its boot
([backup and recovery](../operations/backup-and-recovery.md#restoring-one-store)).

### Mirror readiness

`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` asks for per-item paths; a replica serves them
only while mirror readiness is green as well (`server/knowledge/app/mirror_readiness.py`).
They are the paths that read under a person's or a registrant's authority, and the adds
and assignments that need a namespace's mirror: a connected or crawl source's reads and
sync turns, a live read, a worker's protected reads and its setup, a connected or crawl
add, a member-access add, a recording add for its attendees and a worker's mirrored
assignment (`sources.mirror_refusal`), an observed add (`sources._require_observed_mirror`),
what `access.explain` answers of a connected or crawl source's copies, and the
`mirrored_sources` answer of `ops.capabilities`. A shared-credential mirror's copies are
read through their lists, and its sync turns run, whatever readiness says. Readiness is
green while every prerequisite holds:

| Prerequisite        | Holds while                                                                                                                                                                                                                                      |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `census_complete`   | every op that answers content has a per-item census class                                                                                                                                                                                        |
| `sinks_checked`     | each cache, receipt and record in this build's sink census checks the mirror mark before it writes (`per_item_sinks.SINKS`)                                                                                                                      |
| `sessions_checked`  | each store in this build's session census checks the mirror mark (`per_item_sinks.SESSIONS`): an assistant's, and a conversation's turns (`labels.turn_label`); each other op that stores a session's content is session content (`SESSION_OPS`) |
| `write_attribution` | every live replica records per-item reads and attributes the writes drawn from them (`labels.per_item_ready`)                                                                                                                                    |
| `fleet_mark`        | every live replica runs the per-item migration (`label_scope.PER_ITEM_MIGRATION`), so no replica of the release before it serves                                                                                                                 |

The two censuses are build facts: `tests/unit/test_per_item_sinks.py` fails a build in
which a listed store does not check the mark or a listed op is not session content, and at
run time each check finds every listed function in the build and reads each listed op's
mark. No test finds a store the census leaves out, so `sinks_checked` says only that the
listed stores check the mark. A prerequisite that does not hold reads `red`. One whose check
raises, cannot read the fleet or runs past `readiness_check_timeout_s` reads `unknown`, and
`unknown` wins over `red`; either serves nothing. Readiness is evaluated where the switch is
read, not only at startup, because the fleet mark turns true only once the last replica of
a roll starts. Each replica keeps its answer 15 seconds and runs one evaluation at a time,
started up to a check's bound before the answer expires, so a call waits for one only after
a quiet spell; the transports refresh it once per call and the sync once per pass. The
fleet's answer is kept `FLEET_CACHE_S` (30 seconds) per process, so every replica turns
green within about 45 seconds of the fleet mark, with no restart. Startup logs the state,
`loom doctor` prints it (`mirror_readiness`) and Deployment settings shows it beside the
switch, each prerequisite with its state, in the same words; while the switch is on and the
fleet mark is red, both name the rolling window in which replicas of the previous release
serve mirrored sources. The switch is read at startup: a `settings.set` that turns it on
while readiness is not green is refused 409 `mirror_readiness_red`, naming the
prerequisites that are not green and the step, which is to set
`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` once readiness is green and restart. Any other
write of the switch meets the refusal of every setting read at startup.

With the switch on, readiness that is not green is a wait, never a refusal of what a
source stands on. The sync leaves the connected and crawl sources for its next pass with
their sync state as it was, as it leaves a source whose upstream is held, and a connected
source's media job waits (`source_busy`) with its transcript kept. A connected or crawl
source's standing reads readiness again at each check, among them the one before each
upstream request of its checkout and a write's commit guard: a turn that finds it no
longer green, in a read or a write, ends there with its sync state as it was and no file
given up, and a media job that finds it so while it reads its media or writes its copy
waits as it does before either, its attempt not spent. Requests are refused as with
the switch off: a connected or crawl source's access rule answers `unavailable` with
`mirrored_sources_off`; a member-access add, a recording add for its attendees and a
worker's mirrored assignment are refused with that reason; and a connected add answers as
for an unavailable connection (`CONNECTION_UNAVAILABLE`), a crawl add as for a refused
crawl authority (`CREDENTIAL_REFUSED`).

What a request that served a per-item item stores after its reads consults its mirror mark
(`request_work.mirror_marked`), and the transports answer a marked MCP call alone, so no
later call of its batch writes after it: the model response cache and the code answer
cache keep nothing of it, `memory.ask` stores no precedent of it, it records no search
miss, and its read receipts go to the private table. An assistant answer that read a
mirror is private to its session, keeps no proven query and is never recorded. The turns
of a session arrive in later calls, each session content, which a client stops sending
once it saw `mirrored: true` ([the session rule](#the-session-rule)); a later write drawn
from per-item reads, such as a run's outputs, takes them through its label
([labels](labels.md)). A conversation turn takes the per-item outcome of the reads that
attribute it (`labels.turn_label`, [labels](labels.md#a-conversation-turn-drawn-from-per-item-reads)):
`conversation.append`, `conversation.import` and `conversation.save_message` store a turn
drawn from a per-item read under its reader's kept entry, or for the readers every item
admits, in the thread's derived shadow, and a shared conversation serves it to them alone.
A marked request whose reads attribute its turn to no item is refused. No export op reads a
mirror, and none stores what it reads inside its own request (`per_item_sinks.EXPORTS`).
`tests/unit/test_per_item_sinks.py` reads each store's function and fails on one that does
not consult the mark, and on an export op whose handler module marks a request or reads
through a module that does. [The session rule](#the-session-rule) reads the switch itself,
so session protection follows the operator's setting while readiness is not green.

### The permission list

Each mirrored document carries its permission list in an `access_json` column of its row
(`loom.documents`; under the Postgres authority it rides in the head's `row` jsonb, with
no Postgres migration), written by the turn of the source that owns the document:

- `emails`: the people the store grants any role on the whole file, lower-cased, and, by
  credential mode:
  - `connected`: the owner, whose account listed the file in that turn, entered as the
    source's `owner_subject` (an `owner` entry, never an email, and never the
    connection's store email), since the owner chose the item and can open it. When the
    store will not give the file's list, the list is the owner alone, not `unread`.
  - `crawl`: a person the crawl listed the file as, only when they own it or the
    permissions read as them name them, never from a read by an item or folder id or
    from a shared-with-me entry, which the store also gives a link-only share someone
    opened. An unreadable list holds the file's owner if a crawled person owns it, and
    is otherwise `unread`.
  - `shared`: nobody more; its service account is no reader, so its unreadable lists are
    `unread`.
- `groups`: group emails. A crawl's directory read expands the groups it selects, and the
  groups nested in them, into `loom.knowledge_group_members` (one row per source and
  group, with its members and `read_at`), keyed by the address the selection or the
  parent's member list gives. A group is selected by its primary address, the one Drive
  names on a permission; a group selected by an alias has its row under the alias, which
  no Drive permission names, and a group neither selected nor nested in a selected group
  has no row, so either admits nobody, and a file reached only through it shows only to a
  crawled person who owns it or whom its list names. A turn writes at most
  `LOOM_KNOWLEDGE_CRAWL_MAX_GROUPS` groups and tombstones at most that many of the groups
  it no longer reaches; with more stale groups left it records no listing, and the next
  turns tombstone the rest. Until a dropped group's tombstone lands, its row still admits
  its members. A connected or `shared` mirrored source reads no directory and expands no
  group, so a file shared with its readers only through a group shows only to the people
  whose own account listed it. A worker source's memberships come from its
  [identity stream](access-lists.md#identity-stream), and a row admits its members while
  the stream is on and the row is within the source's `permission_lag_bound_s`. Each
  publication, and the last page of each identity turn, also writes the source's
  over-cap row: a reader in more of the source's groups than
  `LOOM_KNOWLEDGE_IDENTITY_MAX_GROUPS_PER_READER` is admitted there only by an entry that
  names them, and a group is no fresher than that row.
- `domains` and `anyone`: a domain or public permission the store marks discoverable. A
  link-only share (one the store marks not discoverable) is left out: it lets someone
  who holds the link open the file, not find it.
- `unread`: no current list is known; such a list carries no `owner`, `emails`,
  `groups`, `domains` or `anyone`, and admits nobody.

For `gdrive` the list is the file's `permissions`, read with the listing, or with
`permissions.list` when the listing leaves it out; for `linear`, the active members of
every team the project belongs to, a member of unknown state admitting nobody; for a
connected `notion` source, the owner alone, so only the owner sees a page. The list
lives and dies with its document: a retirement's tombstone carries no list, and no read
op returns the column.

A list may name its `origin`: the upstream object whose list the item carries when it is
not the item's own. A `linear` issue's list is its team's members, so it names the team
(`linear://<organization>/team/<id>`); a Drive file's list is its own and names none. The
origin admits nobody and is never compared when a list is checked; it tells a reader of
the list where to look upstream. A build before the field reads a list with an unknown
key as `unread`, so a turn writes an origin only once every live process runs a build
that reads it (`LIST_ORIGIN_MIGRATION`).

### Embedded parts

An item may embed a part whose readers are not the item's own, as a Drive file's comments
are: Drive shows them to its commenters and editors, never to a viewer. A mirrored copy of
a `shared` source that takes `include_comments` keeps a part inline only when its readers
are the file's readers (`inline` in `server/knowledge/domain/parts.py`). Any other
part is cut from the text and stands as one placeholder line
(`[An embedded part with its own access is not shown here.]`), so no reader the file's
list admits reads a comment they could not open upstream. A cut part is left out and
counted in the sync status's `parts_left_out`; no part is stored as an item of its own.
A section that is cut whole is read only to its first comment, which says whether there
is one to count.

A copy that keeps its comments names them in its metadata (`source_parts_inline`), and
the list refresh reads that mark with the list of the commit it rewrites: under the
Postgres authority the copy's newest commit, one ClickHouse has not published yet
included. When a listing finds some reader of such a file who may not read its comments
(a person added as a viewer, or a commenter made a viewer, which leaves the file's own
list as it was), the copy takes only the entries both lists hold and is fetched again,
and that write places the comments for the new lists. The fetch comes in the same turn
unless the turn's pass bound is spent; a copy the bound leaves unfetched stays narrowed,
and a later turn's refresh marks it again.

### Org identity evidence

An org admin may designate one source assigned to a worker, with its
[identity stream](access-lists.md#identity-stream) on, as the org's identity source
(`org.set_identity_source`; Settings → Identity). Its memberships are evidence for every
source that declares `group_evidence: org`: such a source's group entries read the org
identity source's memberships instead of its own. A source admin declares it, after a dry
run that lists the 100 most named of the matches between the group entries the source's
copies name and the directory's groups, the copies naming each entry and the members the
directory adds beyond the source's own evidence, and counts every match
(`groups_matched`, an entry that matches two groups counted twice), since the confirm
admits them all. One statement matches the entries the copies name with the directory's live
groups before it orders and cuts them, so a match named less often than entries the
directory does not hold is still listed or counted; only the listed matches have their
members counted. The dry run of `org` is marked as a request that touches a mirror, and
its answer carries `mirrored: true` ([the mirror](#the-mirror)), whether or not the
namespace has a mirror yet, so the flag tells nothing of what the namespace holds. The
confirm sends the dry run's `preview_sha256`, which holds while the source's version and
the designated source are unchanged. The declaration and the designation are two people's
acts: the declaration trusts whichever source the org admin designates, and both are
journalled as widenings. A group entry matches a directory group by its stable id; by one
of the group's addresses only where the source declares the directory authoritative; and
never by a display name, so a group the directory knows only by its name admits nobody.
Only a source whose copies are mirrored may declare it (`group_evidence_unmirrored`
otherwise), so no dry run of a source with no group entry confirms what a later switch to
mirrored access admits. On a source assigned to a worker only the subject that assigned it
declares it (`SOURCE_MANAGED_BY_REGISTRANT`), and a source worker's own registration
refuses it (`SOURCE_WORKER_OWNED`).

A designated source's turn writes under the org's key (namespace `''` of
`loom.knowledge_group_members`) whatever its `access`: each group's own members
(`org-identity-direct`) and, at the turn's end, each group's members flattened through the
groups it holds, breadth first, at most `knowledge_identity_nesting_max_depth` levels
(`org-identity`). A path deeper than that is cut and its members are not admitted through
that group; a group held back into a cycle is cut once. The cuts are counted as edges
between groups, each once per turn however many groups' walks cut it (`depth_cut`,
`cycle_cut`, on `org.identity_source` and on the source's `inspect`). A depth cut is an
edge from a group exactly the bound below some group, by its shortest path, to one that
group reaches by no path within the bound: members reached only through it are not that
group's. Only a group whose longest path below passes the bound can cut one; the walks of
those groups run breadth first together, 1,024 at a time, each group reached carrying the
walks that reached it as the bits of one integer, so a group many of them hold is crossed
once per level of a pass, not once per walk. A cycle cut is an edge back into the path of
one depth-first walk over the turn's groups, one for each cycle it breaks. A group
flattened through one whose members were not read whole admits nobody. The flattening
reads each group's own members once and joins the members of a group several groups hold
once, so a directory where many groups hold one large group reads that group once, not
once per holder; each holder's flattened row still carries the large group's members, and
the turn's end hashes each address once however many rows carry it. The planning of the
walks and their joins run off the event loop a page of walks at a time, and a page ends
once the walks it joined hold the members one page of the turn sends (50,000), so the
large group's holders are joined over many pages, not in one; each page plans only the
walks no earlier page planned. The turn also writes
a row per address a directory record lists, kept only as
`person_hash(org, "email", address)` with a state (`loom.org_identity_people`), and the
record's other addresses as `verified` aliases, `origin: directory`, of the person whose
account holds its primary, through the org's alias claim check; an address the person
already holds as an alias an admin entered, `pending` included, stays the admin's. A page
proves again each directory alias its records still list for the alias's person, setting
`proved_at` to the turn's claim time under the org's alias lease, so a page whose records
list an alias takes that lease even when it claims none. A complete turn retires every
group and person it did not list, past the bound on one source's groups, and every
directory alias no page of it proved. The proof is of the (person, address) pair,
not of the address: an address another record lists now keeps no alias of a person whose
record no longer lists it, as when that person left the directory or no longer maps to one
active account, and the other person's claim, refused while the alias stood, passes at the
next turn. An alias the turn holds out is not proved again, so the turn retires it too. A
directory group it did not list keeps no address or held group, so it matches no group
entry. That retirement, and the count of readers past the per-reader cap, run after the
turn is proved again but outside the sources lease, whose hold is bounded for a few
statements: they admit no one, and remove only what the turn did not list. The
retirement's directory alias pages hold the org's alias lease, as every alias change does,
so a user erasure's alias delete lands wholly before or after each page. When another
change holds the lease past 10 s, the page's call answers 503 `GRANT_BUSY`: the turn ends
unfinished, and the next turn reads the whole directory again.

Each write of the turn holds its source's sources lease from its proof that the source is
still designated and active, and its read of two keep-out lists, to its insert: the
erasure keep-out entries of the source's namespace, and the people rows in state `erased`.
An address either holds is left out of every membership and alias; the addresses of the
directory's people held out are counted (`kept_out`, of the last complete turn). A list
that cannot be read writes nothing, and the turn is not complete. A user erasure writes
the user's addresses `erased` first, waits for the designated source's running turn, then
rewrites every org membership row that names the user without them. It finds those rows
by their member counts and reads and writes them whole within the members one page of the
turn sends, since each holder of a large group carries all of its members. An `erased`
hash is never lifted, since a refusal record outlives the person on purpose: an address
the org later gives to someone else joins no org membership and no directory alias, so
that person is admitted through their sources' own evidence and their grants, as a person
outside the directory is, and `kept_out` shows how many listed addresses are held out.

A clear writes the designation off under the source's sources lease, which every write of
its turn holds from its proof to its insert, then retires every org membership, directory
alias and people row before it answers. The retirement runs on every clear, so a clear that
failed part way leaves no source designated and clearing again finishes it. A replace keeps
them serving until the new source's first complete turn retires what its directory lacks.
Each `knowledge_source_retire` pass counts a designated source that has run no complete
turn within its bound into `loom.knowledge.identity.org_stale` (`LoomOrgIdentityStale`),
the bound counted from the designation until its first complete turn.
While designated, a source's identity stream cannot be turned off (`org_identity_source`),
and `org.identity_source` shows only turns that ran under the org's key since the
designation. A removal of the designated source, or of its namespace, writes only the
inactive row, which ends its turns' writes, and the source's name is not taken again until
that row no longer holds the designation; the `knowledge_source_retire` worker retires
its evidence, in the first `ORPHAN_SECONDS` (10 s) of each pass. Until then the removed
source's evidence serves: about one pass for each 10 s of retirement work, passes
`knowledge_source_sync_interval_seconds` (900 s) apart while work is left and the first
within `knowledge_source_sync_idle_interval_seconds` (1,800 s) after an idle pass, so a
directory near the per-source group bound (50,000) can take several passes.

### Who may read

A reader sees a mirrored document when all of these hold:

1. The reader holds `viewer` on the source's namespace (the ordinary gate).
2. The document's owning source (the registry row whose `source_id` matches its
   `source-id` tag) is active and has a last complete listing that started within
   `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS` (default 3600) of now, read from its row in
   `loom.knowledge_source_listings`.
3. The person the token reads as (below) is the list's `owner` entry, compared through
   `canonical_subject`, or one of that person's verified emails is in the list's
   `emails`, or in the members of one of its `groups` from a members row of the
   document's owning source read within `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS` (by
   its `source-id` tag), or that email's domain is in its `domains`, or its `anyone` is
   set.
4. When the source sets a `recheck_after_s` and its last complete listing started longer
   ago than that, the source, asked live for this reader once the read has closed its
   mirror streams, admits the reader. A copy the source denies is left out, and one it
   gives no answer for is withheld
   ([a source's recheck age](../features/knowledge.md#a-sources-recheck-age)).

Search and listing ask one thing more of a copy the list admits only through `domains`
or `anyone`, an org-wide or link-shared one: unless the source sets `discover_org_wide`,
they show it only to a reader the list names by owner, email or group, and a read by
address serves it to every reader the list admits
([who discovers a copy](access-lists.md#who-discovers-a-copy)). A Drive source keeps a
domain or `anyone` share only when Drive lets people find the file
(`allowFileDiscovery`), so its `anyone` copies are public and shown, and its domain copies
are org-wide and hidden until an administrator sets the switch.

The reader's verified emails are its subject's directory emails that
`VERIFIED_EMAIL_SQL` admits (an SSO account's or a linked one's,
`server/core/grant_sql.py`), and nothing else: a subject that merely spells an address
is not one, and neither is a connection's store email. The predicate's passwordless
arm covers nonempty contacts from verified SSO provisioning or operator linking.
Password signup hashes the supplied password before storing its claimed address;
ordinary namespace registration cannot write a contact address or password hash.
The internal reader resolver retains the uncached canonical subject independently of
verified emails and reads actual active contact rows for email proof.

Signed hosted-domain evidence lives in `sso_links.hosted_domain` and `issuer`, written
after the final SCIM check under the account ownership lock. A domain matches only
through a current linked row naming the active passwordless account's contact, with the
configured issuer and its signed hosted-domain claim. Empty defaults, missing claims,
issuer changes and generic link changes deny domain access. Neither a linked password
account's email nor a bare verified address proves domain membership. These identity
inputs alone expose no mirrored document.
A request keeps a monotonic mirror mark in its existing work bag, shared with child
legs. An unbound direct helper serves no mirrored content. Active registrations, mirror
bindings and listing starts are read in sequence before candidate permissions. A failed
unconditional read names `knowledge: mirror_unread` in the answer's `degraded`; a failed
candidate read invalidates the whole mirror plan without that marker. Checked adapters
cover search, get, outline, download and listing. Other readers, marked-request sinks
and session protections remain prerequisites to enabling mirrored sources.

`documents.access_keys` and its bloom index select coarse candidates under the
ClickHouse authority. Owner and group buckets retain candidates needing identity
resolution; Unicode buckets retain matches whose database and Python normalization
can differ. Every candidate still needs the current strict permission check. Under
the Postgres authority these keys do not filter candidates: an unpublished head may
widen permission. Both chunk-frequency views exclude mirrors, and a lexical-statistics
rebuild refuses their names before reading or writing statistics. Mirrored lexical
scores use fixed corpus constants.

The checked list projection reads title, description, tags, blob metadata and the
stored preview only at an admitted live document version and revision. Under Postgres,
the current head supplies these fields and computes only the first 220 content bytes
in the database, including for encoded text; no full body crosses into the list reader.
Chunk counts belong to that same storage copy and revision. They count distinct
embedding-model and section-index pairs, including sections awaiting embeddings, among
every chunk of the revision ClickHouse reads as live. A count serves no chunk, so it is
the same statement under both authorities, whatever chunk version the head records
([knowledge search](storage-authority.md#knowledge-search)). Permission and
serving-state proofs must remain current through the list's final read before any count
or lookahead is returned.
Metadata discovery groups complete public address families before a public cursor or
limit. Postgres reads internal pages of 64 rows, releasing the connection before
permission checks; it reads every page without a candidate cutoff. Ordinary shadow
checks read bounded batches independently of public filters and cursors. They cover
the ordinary listing's published rows and its unpublished Postgres heads; requesting
superseded rows also lets an ordinary tombstone shadow a mirrored copy. Mirrored
candidates remain live-only.
Listing chooses the newest admitted complete copy of a public address, with a stable
storage-identity tie break, before applying public tags, URI prefixes or the cursor.
An ordinary copy wins its entire family before these filters. Selection retains only
one current family, bounded shadow batches and the requested page plus one lookahead.
After selected projections and counts are read, ordinary shadows, permissions, identity,
document versions and recorded chunk serving state are checked again for every retained
copy, including the lookahead. A lost proof drops the whole mirrored leg, so it cannot
leave a stale cursor or reveal a removed row through the page's continuation.

A token reads as one person, for both the `owner` entry and the emails, or as nobody:

- a person's own session token (a primary token whose own `sid` claim names a sign-in
  session, with no `creator` claim) reads as that person; a token minted for a subject
  without one reads as nobody;
- a token minted for one person alone that says so (a `reads_as_creator` claim, which
  only the person's own primary first-party sign-in session can mint through
  `POST /v1/me/personal_tokens.create`, for the dashboard's own-agent connection flow;
  delegation never copies it) reads as its creator;
- a delegation token, which a bot the person consented to exchanges every few minutes
  (`sub` and `creator` the person, `act` the bot; [bots that read as a person](delegation.md)),
  reads as the person;
- the assistant's answer token, delegated from the caller's for that answer alone,
  carries a reads-as claim that the bridge sets at delegation to the person the caller's
  token reads as, or to nobody, and reads as that; asked on a registered bot's own token
  (next), it carries `reads_as_bot` instead and reads through the bot's mappings as that
  token does; the check never infers either from the token's `jti` or consumer, and no
  token delegated from it reads as anyone;
- a registered bot's own token (`sa:<name>`, no agent's, acting for nobody, made from no
  other token, on a server that requires sign-in) reads as the principals a source's
  `reads_as` mapping names for the identity labels the bot's row declares (below), on
  that source's copies only, and as nobody elsewhere;
- every other token (a service account made for tools, CI or a team, an end-user token,
  whatever their `creator`) and a request sent on behalf of another person
  (`X-Loom-On-Behalf-Of`) reads as nobody, so it sees only `anyone` documents.

A bot reads through a mapping as follows. Its row declares identity labels
(`loom bot create --reads-as LABEL`, `reads_as` on `/v1/admin/bots.create`), read from
the row by `bot_flags.for_subject` and never from the token, so a replace that changes
them reaches the bot's next token at once on the replica that saved it and within
`LOOM_GRANT_CACHE_TTL_SECONDS` elsewhere. A namespace administrator maps a label, on one
mirrored source shared by the namespace or assigned to a worker subject, to
`user:<email>` and `group:<name>` principals (`knowledge.source.update` with `reads_as`,
stored in the source's options). A copy of that source admits the bot when its list names
a mapped email, or a mapped group whose members row of the source is current and not
deleted, whoever its members are: the mapping says the bot reads as the group, and the
row says the group still exists upstream. A source assigned to a worker subject has its
memberships read only while its identity stream is on, each row current within the
source's own bound, so its mapped groups admit nobody while the stream is off. A source
that declares `group_evidence: org` reads its mapped groups from the org identity source's
rows, matched as its group entries are ([org identity evidence](#org-identity-evidence)),
and reads no over-cap row for a bot. The bot is never admitted as a list's
owner or through a domain; an `anyone` list admits it as it admits every reader. A
delegation token of the bot, its agents' tokens and a bot acting for a person read no
mapping and cost no row read. A token alone cannot tell a bot from another service
account, such as a self-signup agent's, so each `sa:` token on its own costs one memoised
row read; the registry's options are read only when an active bot holds the name and
declares a label. An unread bot row fails the leg with `knowledge: mirror_unread` for any
such token, and a stored mapping that does not read maps nothing. Search
and listing narrow their candidates for such a bot to `anyone`, `group` when a source
maps a group, and the mapped emails; the strict check per source still decides. A fresh
read of a cited copy checks the list it reads now for the bot the same way. Only a
mirrored source holds a mapping: an assignment that switches a source to namespace
access drops it, and a retired row keeps none.

A mapping never names a person: a bot reads as a person only through that person's
consented delegation. `knowledge.source.update` refuses a `user:` target the mapping adds
that is an account's verified email or login handle, or a verified alias of one, with
422 `reads_as_person`, reading the directory as a decision read, a few addresses at a
time; an address it cannot resolve to one account counts as a person, and a directory it
cannot read refuses the call. A target the source already maps is not read again, so a
change that only removes targets reads no directory. A target that becomes a person
after it was mapped admits nothing: the read path drops each mapped email
`reader_identity.persons_among` answers, and a fresh read of a copy looks up every mapped
email as a plan does, whatever its list names. `persons_among` reads through
`check_persons`, which keeps each answer per process for `LOOM_GRANT_CACHE_TTL_SECONDS`
under the org's alias generation, which a link, an unlink or an alias change bumps; the
write path's `refused_persons` reads uncached. A failed lookup admits nothing and is not
cached, but is not taken for a person: `check_persons` answers it apart, and the read
counts as the server's failure in the request's ledger row (the deployment's event views)
whatever [private work](live-broker.md#private-work) runs the plan's check. A plan that
serves a mirrored copy marks the request as a mirror's, which the SLOs leave out; one
prepared only to count the copies a per-item scope leaves out, or only to check the items
of the request's own rows (`PerItemScope.checks_rows`, set while a read checks its rows'
items without serving a document, as a memory read's label scope does for a request that
serves only its own per-item rows), does not, so where nothing else marks the request the
failure counts in the SLOs too.
`knowledge.source.inspect` lists the targets Loom knows as persons in
`reads_as_person` and those it could not look up in `reads_as_unchecked`, and the
source's details in the dashboard mark both.

Each mapping that adds a target is a confirmed widening. A dry run (`dry_run`) writes
nothing and answers, for each label, each target with the number of the source's copies
in the namespace's live mirror whose list names it, counted in one statement over the
mirror's rows of `loom.documents`, and a `preview_sha256` that hashes the source's
identity (org, namespace, name and source id) with the mapping. A target the source
already maps that admits nothing counts no copy and is marked `refused`:
`reads_as_person`, or `unchecked` when its lookup failed. A group target counts every
copy whose list names it, whether or not the source's members row of the group is current
now: the source's next read of the group can make it current, so the count shows what the
mapping opens and hides no copy that read admits. A copy's source id is a suffix of its
URI, so the statement reads the mirror whole, about 260 bytes a row; it reads at most
`LOOM_KNOWLEDGE_SOURCE_READS_AS_COUNT_MAX_ROWS_TO_READ` (5,000,000) rows, and past them
ClickHouse refuses it from the parts' index before reading, and each count of that mirror
is `null`. The hash does not depend on the counts, so it confirms the mapping all the
same. The call that stores a mapping adding a target must carry that hash: without it it
answers 409 `preview_required`, and with a hash of another mapping, or of a source
removed and added again since, 409 `preview_changed`. A change that only removes targets
needs no dry run, though a hash sent with it is still checked. The governance journal
records each `<label>:<target>` pair added as widening and each removed as restrictive.
`bots.create` with `dry_run` (`loom bot create --dry-run`) answers the same counts for
each source that maps the bot's labels within the caller's org-wide view, at most
`READS_AS_SOURCES_MAX` (1,000) of them, one statement per mirror under the same bound and
a few mirrors at a time, so a mirror past the bound answers `null` for its own sources
only. It counts the first 8 mirrors by namespace that hold a target to count, and answers
`null` for the rest, so one dry run reads at most 8 times the bound however many
namespaces map the labels. It marks the targets that admit nothing the same way, and
saves nothing; Users → Bots counts them for a platform admin who asks.

A replica of a build that stores `reads_as` but does not know `dry_run` stores a mapping
sent with `dry_run`, unchecked, and names `dry_run` in `ignored_args`. The SDKs raise
their not-applied error on that answer (`APPLIED_FIELDS`), so a dry run that reaches such
a replica during a rolling upgrade is reported as a stored mapping, never as a preview;
remove the mapping again if it was not meant to be stored.

The check fails closed. A stale listing, an `unread` list, an unexpanded or stale group,
a link-only permission, a permission the store marks deleted (its address may now belong
to someone else), a grant to one view of the file only (`view`), and a permission type
or role the sync does not know admit nobody. A missing registry or listing row admits
nobody. A leg whose per-request reads (the statements it issues whatever matched, the
reader's canonical subject and verified emails among them) fail shows no mirrored
document and lists `knowledge: mirror_unread` in the answer's `degraded`; a read it
issues only for candidates (the lists, the members rows, the heads) that fails drops
every mirrored result without the marker, so the marker says nothing about what matched.
For the same reason a repository-docs search, its renewal or a listing that passes
`knowledge_repo_docs_timeout_s` under a plan that reads mirrors is dropped without
`knowledge: repo_docs_dropped` or `repo_docs_unlisted`, and the `searched` sentence of an
empty `loom_search` names the repository as searched: its candidate checks run inside
that bound. Each leg reads the registry row and the listing row first and then the
members rows and the lists, under `sequential_reads()`, so a lagging replica cannot pair
a fresh listing row with an older list. It computes the addresses the reader may see
before its `LIMIT`, so a page is never cut short by the check, and caches no admitted
set. No score depends on a document the reader may not see: a mirror's chunks add
nothing to any corpus statistic (the lexical leg's document counts, lengths and term
frequencies), and a mirror leg scores its lexical hits with fixed corpus constants,
which depend on no document, so a namespace fed only by mirrored sources still ranks by
both legs. Under the Postgres authority each leg judges the addresses it is about to
answer by their heads, so a narrowing or a retirement committed and not yet published
already applies, and a missing head drops the address; a leg that cannot read the heads
shows no mirrored document. The implementing pull request measures the leg on a mirror
of a million documents under both storage authorities and puts the figures here.

### Every complete listing reads the lists again

Every complete listing of a mirrored source reads every file, metadata only (id,
revision, permissions): the store does not change a file's modification time when its
sharing changes, so an incremental listing would miss a permission removed. A listing
that reads a list unlike the stored one rewrites the document's row with the same
content and the new list, as `knowledge.update_metadata` without `reindex` does, so no
chunk or embedding is rebuilt; an unchanged list costs no write. A stored copy behind
its file's revision (a fetch deferred, given up or over the size bound) takes only the
entries both its stored list and the new one hold, since its text was shared under that
list (entry by entry, so a person the stored list admitted only through a domain or
`anyone` is dropped, which fails closed); the content write that brings it up to date
carries the wider one. A behind copy that once reads `unread` stays so until that write.
A stored document the complete listing no longer has is rewritten `unread`, with every
entry cleared, then retired on positive evidence, as today. The listing row's start
lands only once every changed list and every such `unread` rewrite of that listing is
written, so a row is never newer than the lists it vouches for. These rewrites are
outside the pass's document cap; the permission reads they need stop at half of what is
left of the listings' share when a turn starts them, so the turn's new and changed files
still get time. Content is fetched only for a file whose revision changed, and a content
write carries the list of the latest listing that read the file, so a fetch the pass
bound deferred never writes an older list; a listing row lands only once every document
written during that listing carries a list it read.

A pass runs the listings first, rotating across the mirrored sources (the one synced longest
ago first, and at a tie the orgs, then an org's namespaces, in turn), and gives them at most
a third of the time the pass starts work in (a quarter of
`knowledge_source_sync_max_pass_seconds`) and their own document bound, while the
namespace sources then have the rest of the pass under theirs. Mirrored files consume
none of the namespace sources' document bound. Their earlier work can reduce the time
left for namespace writes, so namespace progress can vary under the threat model's
timing exclusion. A listing that does not finish goes on from its cursor in the next
pass, and until it completes the source's listing row keeps its older start, so a large
source needs a stale bound longer than the time to list it all. `inspect` and `loom
doctor` report each source's oldest listing start, a mirrored source's to a platform
admin only (a connected source's owner, and the administrators of the namespace of a
source no person owns, read the listing state as a code, exception 3). A
stopped sync hides every mirrored document once the stale bound passes. A search that
reports coverage counts the hidden copies whose list admits the reader (`acl_stale`)
from one read beside each ranked read of mirrored copies, closed at that read's page
size (`ReadPlan.stale_sources`): the source is never searched for the answer, so its
copies neither crowd the sources served nor cost more than that read.

A crawl lists each eligible person's files with that person's access and publishes only
when every listing is complete: each copy keeps the file's own permission list, and a copy
retires only once every eligible presenter's complete listing no longer reaches it. A
copy's absence check spends one unit of the pass budget and asks every eligible presenter
within the pass's time; with no eligible presenter the copy stays, read by nobody.
Unlisted copies already read nobody, so retirement the pass cuts short resumes on the next
pass and the completed listing does not wait for it. A copy whose list is unchanged,
compared with the list the storage authority holds, is not written again; an unchanged
file takes no checkout or Drive grant; and one good read of a file revision's permission
list serves every person who lists that revision, and a failed read is tried again for the
next person. A listing is held back while a publication is owed when the copies are read
or at the end of the turn, and the crawl authority keeps a short margin past the pass's
budget so a turn cut during retirement still closes and records its listing. A removed or
retired source queues its copies for retirement under its mirror and source id, and its
row keeps no credential, selection or approval. An offline restore retires every crawl
source the same way and clears every stored approval, so no restored row admits a reader
until an administrator registers the source again. Every listed file is checked against
the source row, the registrant's cached approval and each presenter's standing before and
after its write, under the namespace's sources lease, which the file's write takes twice;
a turn at `knowledge_crawl_max_files` therefore makes on the order of a million local
reads and competes with that namespace's other source writes for the lease. Every selected
person must see every selected folder or shared drive: an item one of them cannot see
stops the turn, so adding someone without that access to a selected group stops the source
until the item is shared with them or they leave the selection. A turn lists every
eligible person within one pass and keeps no cursor between passes, so a selection is
bounded by what one pass can list as well as by the 2000-person ceiling. Registration, and
every `update` and `rotate`, expand the whole selection within
`LOOM_KNOWLEDGE_SOURCE_PROBE_TIMEOUT_S`, one Directory read and one SCIM read for each
member in turn, with the registrant's standing checked again around each member's reads,
so the selection they can admit is bounded by that timeout too, at a size not yet measured
against a live Workspace. `LOOM_KNOWLEDGE_SOURCE_PROBE_TIMEOUT_S` can be raised to at most
25 seconds; a selection over what it allows answers `BACKEND_UNAVAILABLE`.

### Permission feeds

A mirrored source in a content namespace (Postgres authority only) whose upstream reports
permission changes in a resumable feed keeps its evidence in that feed instead of an hourly
listing: where the listing must read many files' permission lists one at a time, those reads
do not fit an hour. Drive is the one such kind (`permission_feeds.declares_feed`): its
change list resumes from page tokens and refuses a token it no longer honours, which the
feed reads as a gap. Every other source, every source in any other namespace,
ClickHouse-only and Lite keep the listing rule above, and their mirror legs read no feed
row.

A feed source's state is one row of `loom.permission_feeds` per (mirror, source): the cursor
the feed resumes from, the start of its last complete permissions listing (`t0`), how far
the feed is drained, when a gap was found since, and the page size of its next drain
(`page_size`, 0 for the setting's). It holds evidence while `t0` is at most
`knowledge_source_feed_listing_max_age_seconds` (7 days) old, the feed is drained to within
`knowledge_source_acl_stale_seconds` of now, and no gap was recorded since the listing.
Missing or older evidence admits nobody. A mirror leg reads the rows of its feed sources in
one Postgres statement each time it reads its evidence, beside the listing rows of its other
sources, with no cache: a gap recorded on any process refuses the next mirrored read
everywhere. A read of the rows that fails admits nobody to any copy of the leg, as a failed
listing read does. A source's recheck age is judged by how far its feed is drained. Group
observation stays a listing within the bound, as for any source.

Each mirror turn of a feed source drains the feed first, for at most half of what is left of
the pass, so a backlog longer than a pass still leaves the turn's listing and the other
sources their time. It reads the change list from the row's cursor a page at a time: a page
asks each corpus the source reads (each shared drive item's, and the account's own for its
other items) for its even share of the row's page size, at least 1, and stops asking it once
more than the share are in. Each request asks for one more than the share, at most 1,000, so
a share below 1,000 takes one request when Drive fills it, and a corpus gives at most twice
its share and one more. Each changed file comes with its permissions where Drive gives them
(it leaves them out for a shared drive's files and for a file the account may not share,
whose list is read on its own then), and the turn has the namespace's writer write a head
row for the copy's live content version with the new list's access group. A removed file's
copy takes `unread`. The drain checks its time before each list read on its own: a page
whose reads do not fit is left unapplied, since a smaller page from the same cursor may hold
an older change of a file. The page size starts at `knowledge_source_feed_changes_per_page`.
A drain whose first page was cut halves it, since that page did not fit a drain, but not
below one change for each corpus, since a smaller page still asks each corpus for one; a cut
after pages were applied only says the drain's time ran out and keeps it; a drain that
applies pages with none cut doubles it back toward the setting's. The drain writes a changed
size to the row in one statement, so a turn that ends before its state is written keeps it
too. A rate limit or a refused credential on a list read, a list read that gets no answer,
or one answered with a 5xx while the feed is drained to within half of
`knowledge_source_acl_stale_seconds` leaves its page unapplied and ends the drain, and the
next turn reads the page again. No answer is the store's state, not the file's, so it ends
the page at its first read whatever the feed's age: a stalled permissions endpoint costs a
turn one read's timeout. Past half the bound a 5xx is asked once more after the pace, until
the first file of the page asked twice in vain, after which the rest of the page asks once;
a 5xx at the last ask, like a list the store refuses (a 4xx, a redirect, a body that is not
JSON), leaves the copy with no list (`unread`, or a connected source's owner alone) until a
later read of its list, counted in the turn's note: a file whose read keeps answering a 5xx
holds the page back only until the feed is half the bound behind, not until the source's
evidence lapses. Only once the writer acknowledged every head row of a page (the batch's
head insert landed and its lease was still held) does one statement move the row's cursor
and drained time past it. A batch whose outcome is unknown, or one a writer refused, leaves
both where they were, and the next turn reads the page again, so the feed never counts a
revocation as drained before its head row is written. A read of the change list ends with
its drained time at the read's start only when every corpus answered its end; a read cut at
the page bound moves the cursor alone. A refused token, a shared drive the account no longer
sees, or a cursor that lacks a token of a corpus the source reads now records a gap in the
statement that finds it.

The turn's list reads are the permissions listing. Every turn takes a fresh cursor of the
feed before its list reads, so a change made while they run is drained after them. A cycle
of list reads may span turns, and the turn that completes one starts the next, so listings
run back to back; the turn's state keeps the cursor of the turn that started the running
cycle, under that turn's start. When the listing row lands, one statement moves `t0` to the
listing's start and clears a gap recorded before that start; a feed it clears, or one with
no cursor yet, resumes from the cursor taken in the turn whose start the row carries,
drained to that start, and stays without evidence when that turn took none (a cycle that
began before its mirror was a content namespace). A gap recorded after the listing started
stays until a later listing. Only the list reads span turns: the file enumeration a listing
starts with must finish within one pass, in what the drain leaves of it, or the turn writes
no listing row. So the feed serves a source whose enumeration fits a pass but whose list
reads do not fit an hour: those reads must finish within 7 days of the previous listing's
start, 3.5 days each when listings follow each other. A source whose enumeration does not
fit a pass, or whose list reads cannot keep that pace, holds no evidence. A content restore
([content shards](content-shards.md#restore)) marks every feed row of the namespaces it
brings back with a gap, so their mirrored reads admit nobody until a listing that started
after it completes. A namespace erasure deletes the rows of the content namespaces it drops,
and org deletion deletes the org's rows among its Postgres batches.

### Observed access

Some page stores answer an account the items it can open and never an item's permission
list. Reading such a store as `namespace` shows every item to every reader of the
collection; reading it as `connected` keeps one copy per person who connects, and
`mirrored` has no list to check. An observed source (`access: observed`) stores one copy
of each item in the mirror and derives who reads it from evidence the store does give:
an item's reader list is the set of presenters whose own last complete listing, within
the source's bound, held it. A person who cannot open an item never lists it, so the
list grows no wider than the store's own answer to each person, and a listing that
fails or goes stale admits nothing until the next complete one.

A presenter is a person who reads the source's collection, connected their own account
of the source's kind and presented it to the source by their own act
(`knowledge.source.presenter_set`), from their primary sign-in session after reading the
notice. A present is admitted only where the session reaches the source's collection at
viewer (`authz.row_in_scope`), as any op addressed by an org-wide id is, and where the
person's own grants give them viewer there (`sharing.person_role`): the listing pass
reads those grants again for each presenter, so a present it would stop is refused at
once. Either refusal answers as for a source that does not exist. Once both admit it, the
call is filed under the source's collection, whose history rules judge the present before
anything is written (`policy_gate.gate_row`), as for any other call by a row's id. The
notice says that Loom lists and fetches with their account on the source's schedule, so
the upstream's logs show those reads under their name, and who reads what it stores. A
present echoes the notice's version (`observed.NOTICE_VERSION`), and an old version is
refused `preview_changed`, so a person consents to the text they were shown. The act
stays a person's: MCP never offers the op, and a bot, a service token, a minted token or
a call acting for someone else is refused. A stop reads no notice and no grant and asks
no history rule, so it always lands while the source exists; a stopped presenter admits
nothing at once, before any pass runs. A present and a stop write under the namespace's
sources lease and read the source again there with sequential consistency, so neither
writes a row after a removal deleted the source's rows.

`loom.knowledge_source_presenters` holds one row per source and person
(`ReplacingMergeTree(version)`, ordered by org, source and person): the person's login
handle, the connection that presented, the notice version and opt-ins, the state
(`presenting`, `waiting`, `stopped`) and the listing columns a pass writes. The row sits
under the source's collection, which a namespace erasure deletes, and a user erasure
deletes every row of the user (`knowledge_source_presenters.delete`). Removing the
source, or deleting its namespace, deletes its rows (`presenters.delete_of_source`): a
source added again gets a new id, so no row of the removed one would ever match it. A
present, under the namespace's sources lease, counts the source's presenters against
`knowledge_observed_presenters_max`, so a source's reader set has a known ceiling. A
present from someone still presenting, through the same connection, keeps their listing
columns; any other present starts with none, so the reader set never carries a listing
from an account the person replaced or from before a stop.

Registration refuses in this order: a kind with no passed `person_listing` (422
`BAD_CONFIG`, `capability_missing`, naming the word and its probe); a live process
that does not run the migration that adds the presenter table
(`observed.OBSERVED_MIGRATION`; 503 `OVERLOADED`, `rollout_incomplete`, retry after
30 s; a dry run does not wait); sign-in or mirrored sources off (409
`mirrored_sources_off`); and [mirror readiness](#mirror-readiness) not green (409
`mirror_readiness_red` naming each red prerequisite). Only its presenters' own accounts
list it, never its credential, so `check`, `rotate`, `sync_now` and an update of its
items, file kinds, config or other kind options answer 422 `SOURCE_NOT_SERVED`, naming
the removal with its documents and the new add that change what it reads.

#### The listing pass

An observed source's sync turn is its listing pass (`observed_listing.turn`), run in its
namespace's mirror with no request auth. A mirrored source is due every pass, so the
pass runs each sync interval and decides itself which presenters are due. Its turn
starts past the mirrored phase's document bound, which its listings and lists do not
spend; only its fetches wait for a pass with room. Until every live process runs the
migration that adds the listing tables (`observed.LISTING_MIGRATION`, read through
`instances.fleet_at_cached`), the turn lists nothing and ends incomplete
(`observed_listing.ROLLOUT_NOTE`): an older process's erasure knows neither table, so no
row of them names a person while one could run.

1. **Admit.** Waiting presenters are set `presenting`, in the order they presented, while
   the source's rate can list them at its cadence beside those presenting
   (`observed.admitted`). A present that the rate cannot list starts `waiting`
   (`observed_cadence.join_state`), and so does any present while someone waits ahead.
2. **Check each presenter.** A presenter is due at once until their first listing
   completes or fails, then a cadence after their last listing, complete or failed. Before a due
   presenter's listing the pass reads the person's own standing
   (`presenters.still_presents`): provisioning must not refuse them
   (`scim.refuses_subject`, asked of their name and their verified addresses), and their
   own grants must give them viewer on the collection (`sharing.person_role`), read for
   the person, never for a caller. A person who fails
   the check is set `stopped` and their account sends no request. A read that fails skips
   them for the pass and leaves their row, so their last listing ages past the bound.
   Once the listings of step 3 end and their pointers are written, every other presenter
   whose current listing counts toward an item's set is checked the same way,
   `observed_listing.STANDINGS_AT_ONCE` at a time, until the turn's listing part (step 3)
   is out of time. The checks go round those people in person order from where the last
   pass's stopped, a
   place the turn's state keeps as a count (`observed_listing.STANDINGS_FROM`), so a pass
   short of time checks the next people and every one is reached in turn. A person
   deactivated or removed from the collection while their listing was not due counts
   toward no set from the first pass that checks them, and an item only they listed
   admits nobody.
3. **List.** The listing runs through the presenter's own connected account
   (`connected_accounts.presenter_access`), in an upstream draw scope keyed by their
   connection (`upstream_draw.credential_ref(connection_id=...)`), so every request
   counts against their own credential's budget, and the requests the scope drew
   (`DrawScope.drawn`), lookups included, are the listing's count: the presenter row's
   `listing_requests` once it completes, and the
   `loom.knowledge.observed_listing_requests` counter. Each request reads the presenter row
   again and is refused unless the person still presents, or waits, through that
   connection, so a stop or a re-present through another account during the pass sends
   no further request. Up to `observed.LISTINGS_AT_ONCE` presenters are listed at once,
   and none starts once the turn's listing part is out of time: the first
   `observed.LISTING_PHASE_SHARE`, half, of what is left of the pass's mirrored phase
   when the turn starts. The rest of the phase is steps 4 and 5's, so a pass whose due
   listings would take the whole phase still fetches and retires, and the presenters it
   had no time for are listed at a later pass. The listing writes its rows into
   `loom.knowledge_presenter_listing` a page at a time, under a new pass id. Only once
   it completes does the presenter row's `complete_pass` move to that pass id, with
   `last_complete_listing_at` set to the listing's start; the pass writes the pointers as
   soon as its listings end, before anything else it does. A listing that fails, or one
   that lists nothing where the presenter's last complete listing still holds rows, sets
   `listing_failed_at` and leaves the last complete listing standing until it ages past
   the bound. A first listing that fails reads `failed`. Once the pointers moved, the
   pass deletes every
   listing that began before it and that no presenting or waiting person's row names
   (`presenters.delete_superseded`): one a later listing replaced, one that failed, a
   stopped person's.
4. **Store.** The pass streams the source's current listings (each presenting person's
   `complete_pass`) back grouped by address in one read
   (`presenters.current_addresses`), each presenter set held once in memory however many
   addresses share it. Each address comes with its presenters, its latest edit and the
   presenter who listed it first. An item is held back unstored when the kind reports it
   private to one person, or when only one presenter lists it and the kind cannot tell,
   unless every presenter who lists it opted in to storing the items only they open
   (`observed.held_back`) while the source offers that opt-in (the
   `single_presenter_offer` kind option, default on). Every other item's presenter set
   is interned in `loom.knowledge_presenter_sets` before any copy names it. Every stored
   copy's access list is then brought to its item's set, with no embedding and only
   where it changed, before any fetch: a copy whose item no current listing holds, or
   holds only held back, is written unread, which admits nobody. A copy whose listed
   revision differs from its stored one takes only what its stored list and its set both
   admit (`access_list.common`): its set while that did not change, nobody while it did,
   so a fetch that waits or is given up leaves no presenter who lost the item reading the
   old text. Then each listed item is synced as the kind's sync syncs each item it lists
   (`source_sync.sync_item`): a copy stored at the listed revision is skipped, unless its
   chunks are not searchable (a write cut between its row and its chunks), it is marked
   to be fetched again (a narrowed strip rule) or the kind reads it again
   (`ListingAdapter.refetch`: the page store's copy read within
   `source_sync_notion.SETTLE_S` of its revision, whose stamp is coarser than its
   edits), and its links are derived again when they are behind its text. Any other item
   is fetched once, through the presenter who listed it first (the next one whose
   account opens when theirs does not), whose account is opened only then and only while
   the pass's bound has room, and written as the kind's sync writes it. How a fetch's
   error reads, given up or waiting, is the kind's (`ListingAdapter.failure_of`). An
   item given up stays so at its revision: as for every mirrored source, a turn lists in
   full once the full interval
   (`knowledge_source_sync_full_interval_seconds`) has passed or on a full sync request,
   and only such a turn gives each given-up item one more try. The fetches stop at the
   pass's document bound (`knowledge_source_mirror_documents_per_pass`, shared by the
   mirrored phase) or its time, and the rest wait for a later pass; no list waits on
   them. Nothing a page shows of another page is fetched into its text
   (`source_sync_notion.read_blocks` without `other_pages`): every synced block copy is
   left out unread, since its original may live on another page, and a page or database
   mention, in its blocks or its properties, reads `[a linked page]` instead of the title the
   store answers the fetching account (`kinds.notion.leave_out_mentions`), each counted
   with the page's left-out blocks, in the copy's `skipped_blocks` and the turn's
   (`observed.Fetched.left_out`). That page may be one only the fetching presenter
   opens, and the copy is read by every presenter of this one. Neither goes through
   `parts.split_parts`, which places a part by its own access list: the pass knows no
   list for another page's part, and a mention loses only its title, so it reads as a
   link with no title rather than as a cut part's placeholder.
5. **Retire.** In a pass whose fetches all ran, a stored copy whose item no current
   listing holds, or holds only held back, is retired, so once nobody presents every copy
   is retired; until then step 4 has written its list unread. Every pass drops the wait
   of an item no current listing holds, given up or waiting, since the current listings
   are read whole. A listing of nothing where
   the presenter's last complete listing still holds rows fails (step 3) and moves no
   current listing, so an upstream outage that empties a listing retires nothing.

For a kind whose listing is a complete enumeration (its `person_listing` proof), an item
missing from a complete listing leaves that presenter's set at the next pass. For any
other kind, an item the presenter's last complete listing held and the new one lacks is
looked up through their account and stays in their listing while the lookup opens it. A
lookup that fails fails the listing.

A copy's access list names only its presenter set:
`{"presenters": "<set id>", "unread": false}`, the set id being the first 32 hex
characters of the SHA-256 of the sorted, distinct members as a JSON array
(`observed.presenter_set_id`). Its readers are the set's members whose own presenter
row is `presenting` with a complete listing started within the bound
(`knowledge_source_acl_stale_seconds`, `observed.fresh`), read as 604,800 s at most
(`observed.LISTING_BOUND_MAX_S`), half the listing rows' TTL, so no listing a presenter
is judged by expires. A list that names a set and anything else, a set id that does not
parse, and a set whose row does not load all admit nobody. A pass writes the
presenter rows under the namespace's sources lease, and each row only where its version
is still the one the pass read, so a present or a stop made during the pass keeps its
own row.

The cadence is the source's `listing_cadence_s` kind option (default 1,800 s), used
within a sync interval (`knowledge_source_sync_interval_seconds`) and half the bound, at
most the option's day (`observed_cadence.cadence_ceiling_s`). An
add or update with a cadence above half the bound is refused 422 `BAD_CONFIG`
(`kind_options`), as is either option on a source of any other access. One
below the smallest cadence the source's rate meets for every presenter and waiting
person is refused 422 `cadence_unmeetable`, naming that smallest cadence
(`observed_cadence.cadence_check`). An update of an observed source takes these two
options sent alone, which only the listing pass reads; one that sends any other change
with them answers 422 `SOURCE_NOT_SERVED` (`sources._observed_options_alone`). The estimate takes each listing to send as many
requests as the most any presenting or waiting person's last complete listing sent, and
at least what listing the stored items takes at the kind's page size, all a source no
presenter has listed yet has to go on. Each presenter's listing may use half their
credential's rate (`observed.LISTING_RATE_SHARE`), and every listing, up to
`observed.LISTINGS_AT_ONCE` at a time, must fit in the share of one cadence that listings
start in (`observed_cadence.listing_share`): the source's turn runs in a pass's mirrored
phase, the first third of the three quarters of `knowledge_source_sync_max_pass_seconds`
in which a pass starts work, and its listings start in the first half of it, so the share
is half that phase over the sync interval (75 s of each 900 s with the defaults). The
other half is left to storing what they list, whose fetches and retirements stop at the
phase's end, so at every load the check admits a pass still fetches each new revision and
retires each copy no listing holds. A listing begun in its half may run past it, and the
estimate does not count that time. The estimate takes the phase to be the source's own,
which it is not: the deployment's other mirrored sources start their turns in it too, a
native one alone at a time, so where they take the phase the source's listings fall
behind the cadence. Its presenters then go stale and admit nobody, the closed side, and
`LoomObservedListingStale` fires; the admission it made stands. Inspect's counts and
the worklist entry come from one aggregate read of the presenter rows
(`presenters.tally`). When the smallest cadence that lists everyone is above the most an
add or update takes, the worklist entry says that no cadence lists everyone, naming the
declared rate, and the bound while raising it raises that most
(`observed_cadence.bound_raises_ceiling`).

`loom.knowledge_presenter_listing` (`MergeTree`, partitioned by day of `listed_at` and
ordered by org, source, presenter, pass and address) holds one row per item per listing,
with the presenter in `user_id`. Each pass deletes the listings no presenter row names,
so the table holds about one listing per presenter, and the one a pass is writing. A row
expires after 14 days, a whole day's part at a time, the backstop for a delete that did
not run. Removing the source deletes its rows with its presenter rows, and
a user erasure deletes every row that names the user
(`knowledge_presenter_listing.delete`). `loom.knowledge_presenter_sets`
(`ReplacingMergeTree`, ordered by org, mirror and set id) is content-addressed: a pass
that needs a new set writes a new row and leaves the old one. The sets belong to the
mirror and hold person subjects, no content, so removing a source leaves them. A user
erasure deletes every set row that names the user (`knowledge_presenter_sets.delete`),
and the next pass writes each item's set without them. A namespace erasure deletes the
namespace's listing rows and its mirror's sets.

#### Observed reads

Every read path runs the same per-item check (`ReadPlan.check`), so search, list, fetch,
answers, counts and facets judge an observed copy alike:

- `source_access.prepare` reads the observed sources of the read's collections with the
  mirrored ones (`active_sources(..., observed=True)`), only while
  [mirror readiness](#mirror-readiness) serves. It reads the reader's own presenter row
  on each observed source once per request (`request_work.memo`), in one statement for
  those no earlier read of the request asked (`presenters.own_rows`, `person IN` the
  spellings of the reader's login handle), and no source listing. An observed source
  joins the read's sources only while the reader's row is fresh (`observed.fresh`);
  under `keeps_stale`, a row presenting with a complete listing past the bound puts it
  among the stale sources, whose copies a search counts under `acl_stale`.
- A copy is admitted when its list names only a presenter set, the set names the reader,
  and the reader's row is fresh at the instant the read judges. Which sets name the
  reader is one statement per page of hits (`presenters.sets_naming`): `hasAny` of the
  reader's spellings over the page's distinct set ids under the mirror, so a read returns
  no member to Loom, one statement per page. ClickHouse still scans each matched set's
  members, so the bytes it reads grow with the sets' sizes. A set that does not load
  admits nobody, and a statement that fails fails the read closed.
- Discovery's coarse filter (`source_candidates.coarse_filter`) narrows candidates by the
  reader's access keys. An observed copy's list keys nobody, so the filter also passes
  rows tagged with an observed source of the read (`source-id:<id>`), which the per-item
  check then decides.
- A bot under a person's delegation reads as that person (`reader_subject`); a bot on its
  own and a service token hold no presenter row and read nothing.
- `ReadPlan.unpresented` lists, for a plan that read its sources and a caller who could
  present (`source_access.could_present`: in its own org, and there a primary sign-in
  session or a token that reads as its creator, held by no bot and acting for nobody),
  each observed source whose row of theirs is neither presenting nor waiting. An operator
  reading another org's namespace through a platform grant gets no note:
  `knowledge.source.presenter_set` takes its person in the token's own org alone. The
  search renderer adds a `connect_to_read` note for each that the search's source filter
  selects (`knowledge_search.connect_notes`, through `CoverageNotes.add`), so every
  search path and its fallback carry the notes beside the other producers'. A re-prepare
  from a pinned snapshot reads the observed sources' collections too, so the notes stay.

An observed source's listing pass builds a cover (`source_covering.cover_for`) of the
tenant its options keep and hands it to `observed_listing.run_pass`, binding none, so the
sync steps that read the bound cover count no item twice. A collection-wide source of
that tenant in the source's own collection covers its items for every presenter, with no
role read, since each presenter reads that collection. The pass decides the current
addresses, a page at a time, before it holds any back (`observed_listing._uncovered`): a
covered address is not stored, a copy stored before is retired with the absent ones, and
the turn records the count under `covered` in its sync state. Inspect answers neither that
count nor the source's `overlaps`, as for any source whose copies are read per item: both
come from the presenters' own listings, while every
reader of the collection is shown a shared source's other details. The other way, a
connected source's cover counts an observed source of its tenant
(`source_covering._presented`) while the owner's own presenter row there is presenting
with a fresh complete listing, and a copy's set must name the owner (one
`presenters.sets_naming` statement per decided page). A presenter read that fails drops
only the per-item and observed central copies for that pass. While a previous build
serves beside this one, that cover makes the owner's connected copies alternate between
retired and fetched again ([rolling upgrades](rolling-upgrades.md), rule 1041).

### A collection-wide copy of per-item content

A source whose upstream restricts items per person, read as `namespace`, gives every
reader of its collection every item: a choice no permission check later narrows. Loom
lets a person make it only knowingly, and keeps the count of readers they accepted.

`server/knowledge/app/collection_wide_ack.py` decides it. `exposure.needs_ack` holds for
a source stored collection-wide that holds its own credential and whose kind's
`document_permissions` capability says the upstream can restrict items (a chat or
tracker source with no private container, and a code host source no person attested
private repositories for, `github.attested`, excepted), and for a source assigned to a
worker (its reader a worker, a push or a table) that runs a mapped spec
(`assigned_source.runs_mapped_spec`), declared `per_item` upstream rights, or whose card
says it carries mail or reads a table past its access columns
(`exposure.card_needs_ack`). A mapped spec's source declares nothing
(`needs_declaration`), since its spec, not the upstream, decides what each item exposes.
A code host add's dry run is judged as the add stores it once its probe finds a private
repository (`sources._as_attested`), attested, since that add must carry the statement.
A dry run answers what it exposes (read through the source's credential for a kind
`_EXPOSURE_READERS` names, `notion_paths` for a page store; a mail source's mailboxes,
each with the member count its worker last reported complete and the threads it holds,
`mail_access.exposure`; else the roots its items name and the copies it stores,
`exposure.stored_exposure`), its readers
(`server/identity/app/collection_readers.py`: the live grants of the collection and the
collections above it as `sharing.reach_map` reads them, each group expanded through its
members, a grant whose role ranks no read left out, a grant to `everyone` read as every
person granted in the org, and a `public` grant flagged apart only on the collection it
names, the one it opens) and `ack_hash`, a hash of the exposure's digest
(`Exposure.hash_parts`) and the count (`exposure.ack_hash`), never of the access path.
The add's own write verifies the hash sent with `widening.require_preview` (409
`preview_changed`) and stores `collection_wide_ack`: the time, the count, the hash and
an exposure summary of at most 20 roots and their titles (the dry run names up to 200),
never the title of an item under a root. It names no person, nor does a declaration
(`upstream_rights`: its value and time): the governance journal's record of the write
names its actor, so no source option holds a person for an erasure to rewrite. The three
keys live in the source's options (`options_json`, and for a worker row its history
options), written through the governed source write, and the governance journal records
them (`collection_wide_ack` as a limit on its count, `upstream_rights` by value,
`ack_due_at` by presence).

Only a person's act over HTTP acknowledges (`document_rules.person_over_http`, the
predicate of `require_person`, whose act `collection_wide_ack` an update's
acknowledgement takes). Any other caller's add or assignment is stored with
`ack_due_at`, and so is a person's without a valid hash before the fleet runs
`exposure.COLLECTION_WIDE_ACK_MIGRATION`, so an agent can register a source without
standing in for the person who accepts its readers.

Every grant write that adds a person checks the count. Each calls `renew_for_grant` or
`stamp_widened` outside the grant's claim: `widened_by` reads the acknowledged sources
at or under the namespace that still take an acknowledgement (`takes_ack`; one
statement, `store.acknowledged_in`, sequentially, of their address and options only)
and, only when it finds one, the readers before and after the grant, every namespace's
in one read of the lineage grants (`collection_readers.widened_in`). An `everyone` grant
on a lineage, or one being added, takes one more read (`grants_repo.org_people_among`):
the number of people granted in the org and which of the people the grants name are
among them, never the org's list. It lists a source only when the grant adds a reader
and the readers with it exceed the stored count. It counts each subject as the handle
its grant is written under (`aliases.canonical_subject`), so a grant to a verified
address of a person who reads adds no one. A renewal or a stamp skips a source removed
or replaced since. The readers of an `everyone` grant (every person granted anywhere in
the org) and of a group (its members) change without a grant on the collection, so such
a change is counted only at the next renewal, or at the next grant on the collection
that adds a reader.

`grants.create`, `grants.invite` and `grants.approve` run the grant's checks that hold
no claim first (`grants.check_grant`: the role ceiling, the principal, the namespace
name and the field classes), so a grant they refuse renews nothing, then refuse 409
`acknowledgement_stale` until a person's call carries the hash of their dry run
(`grant_hash`, over the op, the place, the subject, the role and each source's counts),
then store each source's acknowledgement at its new count under the namespace's sources
lease, reading it again there. A check under the grant's claim (a downgrade, the last
admin) can still refuse after the renewal, which leaves the acknowledgement at a count
above its readers: a later grant that adds readers up to that count, which the person
accepted, takes no renewal. A join that would widen one becomes a request. The other
writes that insert grant rows (adopting a namespace, a snapshot restore, the repository
maintainers' sync, an instance import, an accepted invitation) stamp the widened sources
due before their write and again after it, and so does every grant write after its own.
A write over several namespaces (the maintainers' sync, an import) reads the
acknowledged sources of all of them in one statement and the readers only of a namespace
holding one, and the check after a write reads the sources and the readers once for
every namespace written. The check before the write answers the people the grant adds to
each place it read (`Widening`), and the check after it (`stamp_written`) counts only
those as added: it runs only when the grant adds someone, and stamps a source whose
readers now exceed its count and include one of them. So a grant to someone who reads
already (an elevation, a re-grant, a no-op join) stamps nothing, however an `everyone`
grant or a group grew since the count was stored, while of two grants that land after
one renewal, or after each one's first check, the check that runs last counts both and
stamps the source. A source acknowledged after the first check is stamped when its
readers now exceed its count, as the acknowledgement's own check after its write does.
An agent share grants an `agent:` subject, which adds no reader, so it stamps nothing.
Before every live process keeps acknowledgements no grant write is checked or stamped: a
check skipped then answers that the grant adds no one, so the check after a write the
mark overtook stamps nothing either, and that check reads no fleet. `keeping` reads the
fleet's state for the migration and refuses with a retryable 503 (`fleet_unread`) while
it cannot be read, so a failed read never passes a write the acknowledgement may need.
Each caller asks before its write (a snapshot restore before its target's claim and
namespace row, once its checks pass, so a refusal leaves no namespace without its admin
grant), and a grant that adds no person (an agent, a service account or `public`, which
`countable` leaves out) asks nothing, a join and an approval included. The readers read
again after an acknowledged write (`recheck`) stamp the source due when they cannot be
read. A stamp that fails there fails the call, though the write has landed: a grant
whose own check after its write ran before the acknowledgement landed stamped nothing,
so that stamp is the only one, and the call answers the store's error rather than an
acknowledgement its readers outgrew. An add starts its index first.

The acknowledged hash binds the roots, so a change that adds one outgrows the
acknowledgement (`outgrown`, by `exposure.adds_root` over the roots the source's items
name, or a mail source's mailboxes before and after the change). An assignment that does
registers again, as a new one would, and its preview states the acknowledgement the row
is stored with until a person sends the hash, from the same decision
(`assigned_sources._asks`). An update that does (a native source's item change, a chat
source's channels) stamps the source due in the same row (`regrown`), since an update
takes no acknowledgement beside another change; a card edit that adds a mailbox stamps
it under the same lease, before its card write (`stamp_mailboxes`), so a card write that
fails after the stamp leaves the source stamped, and its answer's `applied` names the
stamp. Removing roots keeps the acknowledgement. An update that makes a source need an
acknowledgement it did not (`sources._newly_needs`: an attestation of a code host
source's private repositories) is the one exception: it runs the registration rule on
the row it writes (`sources._acknowledged_update`, `register`), so a person's call
carries its own dry run's hash beside the attestation and the items, and any other call
stores the row due now, withheld with no grace period. Every such stamp, a
registration's and a grant's too, goes through `stored_due`: once every live process
keeps acknowledgements it stores `ack_due_at` now, which withholds the source at once,
so a card edit that adds a mailbox hides the source from every reader until a person
renews the acknowledgement; before that it stores no deadline and drops the
acknowledgement the source outgrew, since one held with no deadline reads `ok`, so no
replica withholds a source an older one serves, and the first stamp pass after the mark
gives it the grace deadline.

`access_rule.acknowledgement` (`collection_wide_ack.state`) states, from the stored row
alone, whether a collection-wide source takes an acknowledgement and where it stands:
`ok` while it holds one and no stamp since; `ack_due` or `declaration_due` while it
lacks one, serving until the deadline its options hold (`ack_due_at`, answered as
`acknowledgement_due_at`), or until the next stamp pass sets one while it has none; and
`withheld` from that deadline on, or at once when the deadline does not parse. List and
inspect add `public_grant` from one read of the namespace's own grants
(`collection_readers.opened_publicly`), since a `public` grant opens only the collection
it names. A grant's renewal lists each source with its two counts and no exposure, since
a root's title is the upstream's content and the person accepts the count.
`tests/unit/test_grant_writes_ack.py` walks the server's code for every grant write,
into ClickHouse or the Postgres authority's grant rows, and fails on one that is not
listed with the class it takes.

What the server cannot see in a worker source's row it reads from the source's card
(`loom.knowledge_source_cards`): `mail`, which an assignment writes, and `acl_columns`,
which a table reader's commits report in `table_contract` with every commit of a turn. A
turn whose profile reads none of the access columns sends a commit before its first upload
(`loom_source_worker.sync`), so the report lands before any copy.
`collection_wide_ack.table_reported` runs under the commit's sources lease before the
commit writes anything else: a report that the profile reads none of the access columns
(`exposure.ignores_acl`, which counts any value but `use` or none as ignoring) of a
collection-wide source that holds no acknowledgement and no deadline that has come stores
it due (`stored_due`): withheld at once with no grace period once every live process keeps
acknowledgements, and before that due with no deadline, said only by its card, from which
the stamp pass gives it the grace deadline (`_carded`) until its worker's next such commit
withholds it. Builds that cannot be read refuse the commit (`keeping`, 503 `fleet_unread`)
with nothing written. The card records the value whenever what it decides changes; an
empty one reports nothing, so a card that records `ignore` keeps it, where a declaration
of `none` would otherwise clear the stamp. A source that declares `none` takes no
acknowledgement before that first report (`update_answer` answers none, `acknowledge`
refuses 422 `nothing_to_acknowledge`), so the report withholds it until a person renews
it; one declared `per_item` holds the acknowledgement its assignment's review stored, and
the report stamps nothing (`_unacknowledged`). The source row write ends the turn, as any
does, so the turn uploads nothing after a commit that withheld its source. Every decision
that counts the card reads both columns: a declaration and a Renew through
`collection_wide_ack.stored_says`, an assignment through `_held_card` (the card the call
read, else the stored one), each a `CardSays` with the mail fields, whose mailboxes are
the roots the source exposes, and whether the access columns are ignored, and the stamp
pass through `_carded` and, under the lease, `_card_needs` (`card_needs_ack`). A card that
cannot be read raises there or fails the namespace's stamps, so no registration,
declaration or stamp decides without it; the `access_rule` a list or an inspect answers
reads them through `catalog_admin.cards_of`, which notes `cards_unread` in `degraded`
instead, and its `acknowledgement_needed`, whether the source needs the acknowledgement as
it stands (`collection_wide_ack.needs`, the card counted), so the source card names the
declaration of `none` that ends a stamp nothing needs now only where it is false. It is
false only for a source assigned to a worker that needs the acknowledgement for none of
its declaration, a mapped spec or its card's mail or ignored access columns: one that
lacks nothing but a declaration, or holds only an acknowledgement or a due stamp nothing
needs now. Such a source whose card `cards_of` could not read (`Cards.read`) answers no
`acknowledgement_needed`, since the unread card would count as saying nothing and the
answer false where its mail or access columns make it true. An assignment drops the due
stamp of a source that needs neither an acknowledgement nor a declaration only on a
person's call over HTTP (`_unneeded_cleared`, `document_rules.person_over_http`): the
same assignment sent again by a bot, a service account or an agent over MCP keeps it, so
only a person ends a withhold. A switch to
`mirrored` keeps it on those calls too: the stamp withholds nothing there
(`exposure.takes_ack`), and a bot's later switch back to namespace access, which needs no
acknowledgement, would otherwise store the source served with no person having acted.
An older build (N-1) ignores the report (an extra key of the commit's model) and
never reads the column, which `rmt_carry` keeps through its card writes; its assignment or
declaration can clear a stamp, and N's next commit stores it again.

### Threat model

| Threat                                                                            | Boundary                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | Enforced by                                                                            |
| --------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| A connected person leaks a private file into a team namespace                     | Every connected source is mirrored; its documents live in the mirror, and a teammate sees one only when the store names them. `access` cannot change.                                                                                                                                                                                                                                                                                                                                                                                   | `add` and `update`; the mirror gate; `test_document_source_leakage.py`                 |
| A crawl's registrant reads crawled people's private files                         | No rule admits a source's registrant or owner as such; a registrant reads a file only when the store names them or their own connected account lists it.                                                                                                                                                                                                                                                                                                                                                                                | the access check                                                                       |
| An admin points someone's connected account at files they did not choose          | Only a connected source's owner adds its items or changes `include`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | `update`                                                                               |
| A link-only share becomes a search hit for everyone                               | A permission the store marks not discoverable admits nobody.                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | the access check                                                                       |
| A person stops reading a file and Loom keeps showing it (stale ACL)               | Every complete listing of a mirrored source reads every file's list and rewrites a changed one; a source whose last complete listing is older than the stale bound admits nobody.                                                                                                                                                                                                                                                                                                                                                       | the sync's mirrored listing; the access check                                          |
| A person leaves a group and keeps reading through it (group churn)                | Groups are read with every complete listing into a members row with its `read_at`; a stale or unread group admits nobody.                                                                                                                                                                                                                                                                                                                                                                                                               | the access check                                                                       |
| Auth is switched off after mirrors exist                                          | The `acl-` refusal runs before the auth-off return; mirror legs answer nothing and the sync skips mirrored sources while auth is off.                                                                                                                                                                                                                                                                                                                                                                                                   | `check_authorized`; the mirror legs                                                    |
| A person leaves the org and their connected sources keep syncing                  | SCIM deactivation and disconnect stop the sources and clear the credential, then revoke it at the store; each turn's owner check skips a source whose owner is revoked, deactivated or no longer a writer.                                                                                                                                                                                                                                                                                                                              | `server/auth/scim.py`; the sync's turn                                                 |
| A crawl reads more than its registrant meant, or can write                        | An org-wide role to register, update, rotate, check, sync or remove; the probe requires the store to refuse a write scope; subjects and scopes in the audit row.                                                                                                                                                                                                                                                                                                                                                                        | the crawl probe; `loom.audit_log`                                                      |
| An id-addressed read confirms a mirrored document exists                          | `get`, `outline`, `download` and the inspects answer `found=false` or leave out an address the reader may not see.                                                                                                                                                                                                                                                                                                                                                                                                                      | the mirror legs                                                                        |
| A viewer or admin learns what a mirror holds from an op that is not a checked leg | A source's probe, status and `remove`, and an erasure's receipt, answer codes for a mirror; its counts go to no caller, and the purge rows `audit.mirror_purges` answers under its namespace to a platform admin only.                                                                                                                                                                                                                                                                                                                  | the source ops; the erasure handlers; `audit.mirror_purges`                            |
| A new read path shows mirrored documents to everyone                              | Mirrored documents live in a namespace no grant opens and no listing names; a path that does not read the mirror shows none, and no org-wide scope names an `acl-` namespace.                                                                                                                                                                                                                                                                                                                                                           | `check_authorized` (`acl-[0-9a-f]{24}`); the scope helpers ([the mirror](#the-mirror)) |
| An older build shows mirrored documents                                           | N-1 has no mirror leg, but its org-wide reads return `acl-` rows and so hand out a mirror's name, and its gate admits a wildcard admin token that names it. So no N-1 may serve while a mirror holds rows: the new modes wait for N everywhere, the rollback procedure erases the mirrors with every replica stopped first, and N reports an N-1 heartbeat while a mirror holds rows. An N-1 replica started without that procedure (a bare `helm rollback`) exposes mirror text to an org admin; that residual rests on the procedure. | the rollback procedure; `loom doctor`                                                  |
| A mirrored document's text reaches every reader through a derived row             | Decision mining and dataset extraction skip mirrored documents; a request that touches a mirror writes nothing derived from it outside the mirror.                                                                                                                                                                                                                                                                                                                                                                                      | the sync; the mark                                                                     |
| A store account is linked into another person's Loom account, either way          | The connection is stored only from the browser that started it, with that subject's own dashboard session and the `state` cookie. A connection's email is never a reader identity.                                                                                                                                                                                                                                                                                                                                                      | the connect routes                                                                     |
| A caller injects store query syntax through a filter                              | Filters are fields with patterns, escaped and built by the server; no raw query is taken.                                                                                                                                                                                                                                                                                                                                                                                                                                               | `server/clients/gdrive.py`                                                             |
| A stolen connected credential changes the store                                   | Only read scopes are accepted; the credential is sealed and never returned.                                                                                                                                                                                                                                                                                                                                                                                                                                                             | the connect callback; `server/core/secrets_at_rest.py`                                 |

Out of scope: response timing, and when a pass reaches the namespace sources, which the
mirrored sources' turns before them delay; under a plan that reads mirrors, whether
`degraded` lists the repository-docs leg's own render notes, which follows whether the
leg answered within its bound and so, like timing, can depend on documents the caller may
not see; a resource limit (memory, rows read) that a mirror's size can trip on a
per-request statement, which like timing depends on how much the mirror holds; how fast the shared pass gets to a connected owner's own source, which
its fresh or stale code and per-item status reflect; that a namespace erasure is still
retrying, which a namespace admin sees whatever its cause; a worker an orchestrating
agent starts outside a flagged session's process tree; a person who hands their own
`reads_as_creator` token to a team bot or a CI job, which then reads as them; a session
still open from before an operator lifted the refusal that saw mirrored text then; a
reader who already saw a document and kept its text in a record only they read, or one
their agent chose to write or sent in a call it chose (a follow-up `memory.search` whose
terms come from what it read, recorded in a trace log the namespace's viewers read),
which is that reader's write; that a person able to add a file where a mirrored source
lists can tell, by the file never appearing, that the source is over
`LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS`; the store itself reporting a wrong permission
list.

## Meetings through the shared-folder store

Meet transcripts and notes are documents in Drive. A `gdrive` source reads them as
files: a `folder` item with the meeting folder's link reads it, and individual
document links use the same source.

A transcript Doc in the recognized English export layout is tagged
`ingested_format: transcript` and written as a meeting item
(`discussion_writes.write_item`), dated by its last change, with a `marker` turn map
([discussion contract](discussion-contract.md)): a turn per speaker paragraph at the
time heading above it, with no end time. Its elapsed-time headings and speaker
paragraphs are retained unchanged; the document chunker uses those headings for timed
sections and citation context. The export supplies coarse elapsed points, rather
than a start and end time for each speaker turn. Loom does not infer missing
intervals or use the meeting-ended footer as an utterance endpoint. Edited,
untimed or unrecognized layouts, including meeting notes, remain ordinary Docs
with their content preserved and no turn map.

The source keeps its existing connected-account and mirrored-access checks. A
folder name, transcript shape or attendee paragraph does not grant access.

The `recording` source accepts Zoom only. A stored Meet source remains listed and
inspectable, and keeps its configuration and documents. Its `check`, `rotate`,
`sync_now` and `update` operations refuse with `BAD_CONFIG` and direct the caller
to `gdrive`. Its worker turn records `provider_removed`, contributes no pass
failure and preserves the cursor, pending full request and file waits. Removing
the source deletes documents only when requested. No stored configuration is
rewritten to a sentinel, and no native Meet API fallback remains.

## A Slack source

A `slack` source reads named public channels through the bot token of an internal app
the operator creates for its own workspace ([Slack channels](../guides/slack-channels.md)).
Its items are channels by id (`{type: channel, id: C…}`) and at most one follow item
([the follow item](#the-follow-item)), 1 to 50 in all, each channel stamped with the
time reading started (`read_from`, set by the server, never taken from a caller), and its
config holds `backfill_days` (0 to 3,650, 30 by default) and the workspace's `team_id`. A
thread is read when its first message is at most `backfill_days` before its channel's
`read_from`, and after the retention's cut-off when the source has one: that day is the
channel's read floor (`slack_domain.channel_floor`), and `read_floor_days` is the window
or the retention when shorter, which counts back from today. The notice names the window,
not that floor: a retention change asks for no new notice, so a retention cleared later
never reads further back than the members were told.

An update changes `backfill_days` with no new `read_from`, so every channel's floor moves
by the difference. A wider window changes the notice and needs `members_notified`, as an
added channel does; without it the call answers the notice and every kept readable
channel, the followed ones read included, with the probed ones in `detail.channels`, and
writes nothing; on a request narrowed to an audience `detail.channels` holds the ids the
call sent alone. A changed window writes the row's config and the state's `slack_config`
copy. One that moves a channel's floor down, a followed one's included (`_deepens`: a
wider window, unless a retention no longer than the held window keeps every floor at its
cut-off) also writes a full sync request, so every channel's next walk lists down to the
new floor; any other request the update writes keeps a full one that waits. A narrower
window removes nothing. A window above 365 days is gated on `SLACK_BACKFILL_MIGRATION`
(`source_gates.gate_of`), on add and on update, since a process a release behind bounds
it at 365.

`server/clients/slack.py` sends every request to `https://slack.com/api` and refuses a
redirect. `auth.test` is the first call of a probe and of every turn: a token is accepted
only while Slack's `x-oauth-scopes` names both `channels:history` and `channels:read` and
nothing outside those, `users:read`, `users:read.email` and `reactions:read`, so a stored
token can never read a private channel or a direct message, or write. A token of an app
installed for a whole Enterprise org, a rotating token (`xoxe.`) and anything but a bot
token (`xoxb-`, bare or as `{"bot_token": …}`) are refused. Each request draws its method
from the source's upstream budget at Slack's published tier for it, and a rate limit, a
429 or `ratelimited` in a 200 answer, pauses that method on that source for every process
for its `Retry-After`, or for the minute Slack advises when it names none, with no
request sent ([upstream budgets](upstream-budgets.md)). Two sources on one token have a
budget each, so one's pause does not hold the other back. Errors carry the method and
Slack's code, never a body. Every channel id, message time and email is checked before it
is sent.

A probe reads no message: it answers each channel's name and status
(`conversations.info`) and whether the token holds the scopes that name people
(`participants`, `missing_scope`). `add` refuses every channel that is not readable,
naming each, and an update refuses each added one. A real `add`, and an update that names
channels to add, needs `members_notified: true`, the caller's statement that the notice
`notice_text` builds was posted in each channel; without it the call answers the notice
(`detail.notice`) and writes nothing, even when every channel it names is already held,
so the dashboard's check can carry the mining switch the notice describes. MCP serves no
`knowledge.source.add`, since its input can carry a credential, and refuses an update's
`members_notified: true` before any handler runs (`Operation.person_fields`), so every
recorded statement came over HTTP; the audit row records it with the SHA-256 of the
notice, never the text. A confirmed call whose notice cannot be built, because the
namespace's title was not read, answers 503 `BACKEND_UNAVAILABLE` before it writes.

The sync turn (`server/knowledge/app/source_sync_slack.py`) checks the token, its
workspace, the legal holds, the exclusion list and each channel before it reads a
message. A channel's status moves as follows:

| Stored status                                                                | Slack answers                                      | New status                                                                                                            |
| ---------------------------------------------------------------------------- | -------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `ok`, `archived` or none                                                     | public, unshared, the app a member, not archived   | `ok`                                                                                                                  |
| same                                                                         | archived                                           | `archived`                                                                                                            |
| same                                                                         | the app is not a member                            | `not_in_channel`; the turn fails `not_in_channel: #<name>`                                                            |
| same                                                                         | private, or `missing_scope` naming `groups:`       | `channel_private`, `stopped_at` set                                                                                   |
| same                                                                         | shared with another organisation                   | `channel_external`, `stopped_at` set                                                                                  |
| same                                                                         | `channel_not_found`, confirmed by one history read | `channel_not_found`                                                                                                   |
| same                                                                         | `channel_not_found`, then any other answer         | unchanged; recorded `failing` (`channel_not_shown`) this turn; the turn fails only when every readable channel failed |
| `channel_private`, `channel_external`, `not_in_channel`, `channel_not_found` | not asked                                          | unchanged                                                                                                             |

The app's channels come from `users.conversations` (at most five pages), so a channel the
list holds costs no lookup. A `Retry-After` ends the turn `rate_limited` and pauses the
method's budget until `paused_until`; until then a turn sends the other methods' requests
and ends `rate_limited` again at the paused method's first, which it does not send. The
turn clears the `next_due_at` an older build recorded. The sync state keeps `slack_channels` (each
channel's `read_from`, `name`, `status` and `stopped_at`; an entry made for another
`read_from` starts over) and `slack_config`, a copy of the row's config that an older
build's rewrite of the row leaves in place (`slack_sources.config_of`). With no `team_id`
in either, a turn takes the workspace of the documents stored, and the token's only when
none is stored, so another workspace's token is never recorded as the source's.

#### The mining notice

A read channel's entry records whether the notice its members were last told named
decision mining (`mining_notice`: `named`, `not_named`, or `pending` once the source's
mining was turned on over it). The call that confirms a notice sets it: an add, an update
naming channels to add or read again, from the notice it attested; an entry a sync turn
places, from the source's mining, which its confirmation's notice named: a member-access
source's by the switch in its controls (`slack_sources.notice_mines`). An entry an older
build wrote holds none, and a turn writes `named` for it on a source that mines and
`not_named` otherwise (`slack.normalize_mining_notice`), so the upgrade changes no
channel's mining; no older build mined a member-access source, and turning its mining on
marks such an entry `pending` first.
An entry that holds no walk keeps none: it is set again when the channel is read.

Turning mining on (`slack_sources.update`, gated by `SLACK_MINING_NOTICE_MIGRATION`, and
for a member-access source, whose switch is sent alone into its controls,
`slack_sources.mining_turned_on`) marks every entry that holds a walk and is not `named` as
`pending` under the namespace's sources lease and records when (`mining_on_at`). A turn
already running writes its entries back as it read them, so the waiting state is derived
rather than stored: a channel of a source that mines that is read now (a channel item's own
entry with status `ok`, or a followed or offered channel being read) and whose entry is not
`named` shows status `mining_pending_notice` (`slack_sources.mining_waiting`), whichever of
`pending` and `not_named` it holds. `confirm_channels` takes such a channel and stores its
confirmation in `mining_confirmed` ({channel id: `at`, `notice_sha256`}), which no turn
writes. It builds the notice before the sources lease, so a source whose mining changed by
the time it holds the lease is refused, retryable (`OVERLOADED`). The next turn marks the
entry `named` when the confirmation is not older than the entry's `read_from`, keeping its
walk. Answers, the work list and the decision mining worker count an untaken confirmation
at once. A channel whose copies stay and that is not read now (past the follow limit,
archived, or the app removed from it) keeps them unmined, and is neither listed nor
confirmed: once read again it is listed, or `named` at once by a read again that attested
the notice that names mining.

One predicate, `mining.notice_hold`, says whether a model may read a Slack document: not
when the source records no entry for its channel or its address names no channel
(`no_entry`), nor when its channel's entry holds no walk or is not `named` (`notice`). It
reads the source's channel entries as `mining.notice_entries` (`slack.mining_entries`)
builds them from the sync state's follow members alone: as stored, an untaken
confirmation counting at once, and an entry an older build wrote read by the source's own
mining, so on a source that does not mine such an entry holds its copies. The decision
mining worker builds the entries once per source per pass, and a held row waits with
reason `no_entry` or `pending_notice`; once its channel is confirmed, the row is mined
when it is due again and a pass picks it. After each pass, the process that runs the
deployment-wide part of the sharded workers counts the rows that wait so
(`mining_held_notice`, `mining_held_no_entry` in its outcome) and sets the gauge
`loom.knowledge.source.mining_held` from them; every other process sets it to 0, so the
counts are exported once. The source's `pending_extract` counts only what it may mine.
`loom decisions extract` refuses such a copy, a dry run too
(`mining_notice.copy_mining_hold`): it finds the copy's source by its `source_name` and
asks `mining_notice.notice_hold`, which reads the source's sync state without a lease and
applies the same predicate. `mining_notice.told_of_model_reading` is the answer a later
model read of a source's words takes: true when nothing holds the document.

### The follow item

A follow item (`{type: follow, include: [...], exclude: [...]}`, one per source, counted
as one of its 50 items) names channels by pattern instead of by id: each turn lists the
public channels the app is in (`users.conversations`, at most `FOLLOW_CHANNEL_PAGES`
pages) and follows those whose names match (`slack_follow.resolve`). A matched channel
first waits for its notice (`pending_notice`), and nothing of it is read. Reading starts
only once a person confirms the notice was posted in it (`confirm_channels` with
`members_notified`, an update alone in its call), because a pattern can match a channel
created long after the source was added, whose members were never told; an attestation
on the add would speak for channels that do not exist yet. So adding or changing a
follow item needs no attestation, and each channel's confirmation is the statement the
notice rule needs, made by a person (MCP refuses it, as it refuses `members_notified`)
and recorded in the update's audit row with the channel ids and the notice's SHA-256.

The confirmation is stored in the sync state (`follow_confirmed`: per channel, when and
the SHA-256 of the notice), which only `confirm_channels` writes and every turn reads
again, so a turn that crosses a confirmation keeps it. The hash is checked when a channel
starts reading: a waiting channel, or a stopped one the app rejoined, is read from the
confirmation (`read_from`, the read floor `backfill_days` before it) only when the stored
hash equals the hash of the notice as it reads now, so a confirmation given before a new
window, retention or opt-out reaction changed the notice starts nothing, and a channel
back from private waits for its notice again. A channel already read goes on being read
after a notice change, as a channel item does. A channel the app left, or that turned
private or was deleted, stops after `ABSENT_LIMIT` complete listings without it; one a
pattern no longer matches stops at once. A channel whose copies the source keeps is
looked up on its own when a listing misses it, at most `FOLLOW_LOOKUPS` a turn, taken in
id order from where the last turn's lookups ended (`follow_lookup_cursor`), on every turn
whose listing was read, whole or cut at its pages: one turned private or deleted has its
copies removed even while its resolutions fail. A waiting channel, or one left out past
the follow limit before it was read, is dropped instead, nothing of it read: after
`ABSENT_LIMIT` listings without it, at once when a pattern no longer matches it, and a
waiting one at once when it turned shared or archived. A stopped channel's copies are
retired with `scope_change`, so a rejoin under the same notice restores them; a private,
shared or deleted one's are removed as any channel item's are, and its entry is kept,
never dropped or trimmed, until that removal is done. Past
`knowledge_source_follow_max_channels` the channels left out are named (`follow_capped`)
and not read. The places go to the channels read, then the waiting ones, then the ones
back after they stopped, then the newly matched ones, so a lower limit leaves out a
waiting channel before a read one. A read channel left out that the listing shows private
or shared takes that status, as the channel check sets it on a channel it reads, so its
copies are removed as a read one's. A channel an older Slack source of the namespace and
workspace holds is left to it (`overlap`). A followed channel that
holds no walk (waiting, stopped, an older source's, or left out before it was read) keeps
only its name, status, removal and follow keys in `slack_channels`, so a follow item of
thousands of channels keeps the sync state small. A listing that fails or runs past its
pages, or a turn that cannot read the older sources or build the notice, moves no
channel's follow state, follows no new channel and retires nothing (`follow_read:
failed`). A cut listing, or an unread list of the older sources or notice, keeps reading
the channels already `reading` that the listing shows and the patterns still match
(`slack_follow.still_read`), the channel check reusing that listing; a failed listing
reads none. One the listing misses waits for a complete listing, which alone can count it
missing. A channel item the patterns match is read as the item.

Every reader of the waiting channels applies one rule (`slack_follow.waits`): the entry
is `pending_notice`, the current patterns still match its name (one whose name no
listing gave yet counts as matched), and no confirmation of the notice as it reads now
started it. A new `exclude` pattern therefore takes a waiting channel out of the count,
the source's details and the worklist at once, and a confirmation naming it is refused
(`not_pending`), before a resolution that lists it drops it with nothing read. A
complete resolution and a confirmation store how many channels wait for their notice and
the one waiting longest (`follow_pending_count`, `follow_pending_oldest`: id, name and
since) in the sync state, for a reader of the state alone; a notice or follow patterns
changed since move them only at the next complete resolution or confirmation, a removed
follow item clears them at once, and a follow item change asks for a turn at once. Every
turn recorded while the source holds no follow item clears the follow keys again
(`slack_follow.clear_follow_state`, under the sources lease), so a turn that resolved
the item before its removal and ended after it, or one an earlier build recorded, leaves
no waiting channel behind for the readers below. A list or inspect answer, which builds
the notice, counts the waiting channels itself, from the entries, the patterns and the
confirmations against the notice as it reads now, so a confirmation, a notice change or
a new pattern shows at once.

Three readers take the waiting channels from the sync state. The namespace worklist's
`channel_pending_notice` kind lists each one to an admin of the namespace by the same
rule (`slack_follow.waiting`), so neither a confirmation nor a new `exclude` pattern
waits for a turn; it reads a member-access source's channels from its own row in the
namespace's mirror (`slack_sources.follow_states`).
`ops.incidents` reads `follow_pending_oldest` of the org's served Slack sources and
names each whose oldest wait began
`knowledge_source_pending_notice_incident_days` ago or earlier (`notice_waiting`). Under
the Postgres authority that read casts only the extracted `follow_pending_oldest` object
to `jsonb`, as the rest of the detail may hold text `jsonb` refuses. The gauge
`loom.knowledge.slack_follow_lag_seconds` reads the same time for its `notice_overdue`
check, the seconds past that bound.

### The propose item

A propose item (`{type: propose, include: [...], exclude: [...]}`, one per source, at
least one `include` pattern, refused on a source of private channels) offers the
workspace's public channels its patterns match, the app in them or not. At most every
`PROPOSE_LIST_EVERY` (an hour) since the last try (`propose_tried_at`, whether that
listing ended or not), and on a turn a person asked for since that try, a turn lists the
public channels with `conversations.list` (archived ones left out, at most
`PROPOSE_CHANNEL_PAGES` pages, at the method's documented rate), and
`slack_follow.propose` makes an offer (`follow: proposed`, `origin: propose`,
`proposed_since`) of each unshared channel that matches and that no channel item, follow
entry or older source holds, an older source's offers included. One channel holds one
entry: the follow item never takes a channel an offer holds, and an offer another holder
takes is dropped, so two sources of a workspace never offer one channel twice. An offer
not read yet leaves nothing to retire; a channel read from an offer that an older source
takes is that source's to read, and this source's copies of it are retired. The places
of `knowledge_source_follow_max_channels` go to the follow item's read channels first,
then to the channels read from offers, then to the follow item's waiting ones; the
offers past what is left are counted (`propose_skipped_count`), and a confirmation
starts a read only within what is left, so a confirmed offer the app is in waits as
`awaiting_member` until a place frees rather than leaving out a channel the follow item
reads. A limit lowered below the channels read leaves the channels read from offers out
first, by name (`follow_capped`), their copies and walk kept and their status taken from
the app's listing as a followed channel's past the limit is, so a shared one's copies
are removed; one is read again once a place is free, while its confirmation names the
current notice, and waits for its notice again when the notice changed. Such a channel
keeps its place ahead of the follow item's waiting ones while a free place would read it
again: the app's listing shows it neither private nor shared, and its confirmation names
the current notice (`slack_follow.read_offer_places`).

Loom never joins a channel, and a person adds the app instead: joining would read a
channel that only the source's patterns chose, before anyone there saw the notice, and a
token that could join holds `channels:join`, a scope outside `ALLOWED_SCOPES`, which
`auth_test` refuses before any token is stored. The client has no join call. An offer
holds no channel item, so no history, replies or info call names it, and only the app's
own listing (`users.conversations`) says the app is in a channel; the public listing's
membership field is never read.

An admin confirms an offer as a waiting channel is confirmed (`confirm_channels`, into
the same `follow_confirmed`), and the update's audit row names it in
`proposed_channels`. A confirmation given since the channel was offered, for the notice
as it reads now, reads the channel from the confirmation when the app is in it and a
place is free, and otherwise leaves it `awaiting_member`. Each turn records on an offer
not read yet whether the app's listing showed it (`in_channel`), so the answers show the
step left (`hint`): adding the app, with its handle from `auth_test`; the app in it, the
next turn, while no turn took the confirmation; or a place under the follow limit, once
a turn left the confirmed offer waiting for one (`slack_follow.waits_for_a_place`). List
and inspect count the first and the last apart (`awaiting`, `awaiting_place`), and a
confirmation no turn took yet on an offer the app is in in neither, since only the turn
knows whether a place is free. An awaiting channel is read once the app's listing shows
it and a place is free. A confirmation that no longer names the current notice sends the
channel back to wait for its notice at once (`pending_notice`, keeping its origin), the
app in it or not, and the answers and `confirm_channels` treat it so before that turn,
so an admin can confirm it again before anyone adds the app. A read channel that turned
private or shared, its copies removed, waits for its notice again once a listing shows
it public and unshared, as a followed channel does, so its members are told again before
anything more is read. The patterns apply on every turn that moves anything: an offer
they no longer match is dropped and a read channel they no longer match stops, its
copies retired; the answers, the work list and a confirmation apply them at once
(`slack_follow.awaits_confirmation`). A listing that fails or runs past its pages offers
and drops nothing and is tried again an hour later or when a person asks. A turn whose
own listing of the app's channels fails moves no offer, and a listing due on that turn
counts as failed and is tried at the next turn. `propose_read` keeps how the last try
went (`ok` or `failed`) until the next try, so a failed listing shows until one
succeeds. An offer is never counted missing from the app's channels, which it waits to
join, so one waiting for its notice again stays until its patterns, the public listing
or another holder drop it. The state keys (`propose_listed_at`, the last complete
listing, `propose_tried_at`, `propose_read`, `propose_count`, `propose_skipped_count`)
are cleared on every turn recorded while the source holds no propose item, as the follow
keys are, and `follow_confirmed` and `follow_lookup_cursor`, which the lookups of the
read offers a listing misses go on from, are kept while either item remains.

An offer goes to an admin of the namespace alone: list and inspect
project an offered or awaiting channel, and one waiting for its notice again,
`name_only` to such a caller and hide it, and its count, from every other reader
(`source_items_view`, asked with the admin grant alone). The namespace work list's
`channel_proposed` kind lists the offers to an admin
(`slack_follow.awaiting_confirmation`), and the catalogue lists a channel the propose
item reads, or that the follow limit left out after it was read, as an item of the
source.

### Reading and following a channel

A readable channel has two legs, each listing whole UTC days of `conversations.history`
(999 messages a call, at most 20 pages a listing), newest first:

- **Leg 1** lists today and the two UTC days before on every turn. A thread parent whose
  reply count or last reply changed is fetched (`conversations.replies`) and written as a
  thread; the day's unthreaded messages are written as one channel-day. A channel-day
  whose listing key equals the stored copy's (`listing_sha256`: the title and each
  written message's ts, author id, bot name, raw text and file names, and the lines a
  message's attachments and blocks add to its text; no display name, edit mark,
  reaction or reply count) writes nothing and looks up no name. A thread's
  reply count is compared on its own, and an edit shows as a changed text. An item that
  only grew is rewritten at most once an hour (`REWRITE_MIN_S`), so a busy thread costs
  one write an hour.
- **The walk** lists every day before today down to the read floor (`read_from` less
  `backfill_days`, or the oldest stored day after a Read again moved `read_from` up) once
  every `knowledge_source_sync_full_interval_seconds`, resumable at a day boundary across
  turns (`since`, `before`, `walk_started_at`). A day whose messages alone fill a
  listing's 20 pages is given up as `too_large` (its channel-day would pass 5,000
  messages too) and the walk goes on below it, so one busy day never keeps a walk from
  finishing. A finished walk stamps its start as the channel's `walked_at`, and the
  oldest of those over the readable channels is the source's served
  `slack_changes_reflected_at`.

Every write goes through one funnel, `discussion_writes.write_item`, which stores the text
with its turn map (a speaker, time, permalink and author kind per message) and is where a
suppressor hooks in. The revision `sync_item` compares is the newest reply's time for a
thread and the last message's time for a channel-day; the item time stored as the source
date is the last written message's. The description is a fixed sentence,
`Slack thread in #<channel>` or `Slack messages in #<channel>`: one taken from the text
would hold the first message and its author. The metadata holds ids, counts and keys,
never text, a first line or a person: `source_item_type` (`slack_thread` or
`slack_channel_day`), `source_team_id`, `source_channel_id`, `source_channel_name`,
`source_thread_ts` or `source_day`, `source_first_message_at`, `source_message_count`,
`source_last_message_ts`, `source_reply_count`, `source_listing_sha256`, `read_at` and
`text_sha256`. `every_copy` reads them back, so the next turn compares a listing with the
stored copy without reading its text.

A message's paragraph (`slack_domain.render`) holds its text, then each attachment that
is not a link preview (one with `from_url`, `original_url` or `is_app_unfurl`, whose words
are the linked page's): its pretext, its title with its link, its text, each field as
`title: value`, its footer, its blocks when its text is empty, and its fallback only when
nothing else renders. Under an empty text it then holds its blocks: a section's text and
fields, a header, a context's texts, and a rich text block's sections, lists (`• ` and
`1. `, indented by level), quotes and preformatted code, whose lines keep their
indentation; a blank line of code is dropped, since it would end the message's
paragraph. A message whose text is not empty renders no block, since a client repeats
the text as one. A line that an earlier part of the message already shows (a fallback
that repeats the text) is left out; lines within one part, and every line of code, stay.
A message renders at most `MAX_MESSAGE_CHARS` (40,000) characters and then
`[message cut at 40,000 characters]`. Each turn of a message that carries a bot id or the
bot subtype, or whose member `users.info` calls a bot, has author kind `bot`, the others
`person`. A participant carries `non_human` when it is a bot account: a member
`users.info` calls a bot, or a bot or webhook message that names no member. A turn
writes into the source's sync state row how many messages' attachments or blocks added
a line (`slack_rendered_rich`) and the block types that rendered nothing
(`slack_skipped_block_types`, at most 50 types). They are the worker's own figures: no
op serves them, `knowledge.source.list` and `knowledge.source.inspect` included, and an
operator reads them from the row. A thread's first line, which a `title_contains` rule
reads, is its first message as rendered, so an alert with no text is judged by its
attachment's or blocks' words, and the members those name are looked up for it.

The listing key of a day covers only the lines attachments and blocks add, with each
member named by id, so a colour, a button or a block that renders nothing never moves
it, and a day without such lines keeps the key it was stored with. A day holding a
message whose attachments or blocks add a line is written again at its next listing, and
a thread holding one at its next fetch or reply round;
`loom knowledge sync --source <name> --full` starts every channel's walk at once. A day
whose key moved while its text did not is written once more to store the key, so its
next listing renders nothing. A day or thread stored before turns kept their author,
such as one of plain-text bot messages, keeps its key and serves author kind `''` until
it is written again.

Both legs compare each completed day with the stored copies of that day: a stored thread
or channel-day the listing no longer shows is looked up once more (`conversations.replies`
for a thread, the day's history for a day), and removed as `store_deleted` through
`privacy_remove` only when that second answer agrees and Slack still returns history
older than the copy (below). A rewrite that lost a message
queues `slack_purge_below` (the address and the revision written), and a later turn,
once the entry is an hour old, purges the older versions with `purge_documents(...,
below_revision=..., vectors="window")`, so no version or restorable copy keeps a message
Slack deleted. A reply to an unthreaded message moves it into a thread, with no removal
record: a day that keeps other messages is rewritten without it and its older versions
are purged the same way; a day whose messages all moved is retired through `sync.retire`
and queued in `slack_purge_whole`, purged whole an hour later (`removed_doc_ids` the
retired head, `vectors="window"`). Each queue holds at most 500 entries and a turn purges
at most 100 of each, oldest first; of the moved days, the 100 oldest that neither the
legal holds the turn read at its start nor one at its read beside the call covers
([older versions and originals](legal-holds.md#older-versions-and-originals)).

Slack can stop returning a channel's older history, under the workspace's plan or
message retention settings, and then answers a thread below that limit as not found. So
an absence is evidence only while older history exists: before a removal that rests on
absence alone (`_missing_thread`, `_missing_day` and `_recheck_thread`), the turn asks
for the newest message older than the copy (`conversations.history` with `latest` the
copy's first message, which is exclusive, and `limit` 1). An answer holding one removes
the copy; an empty answer keeps it (`_remove_absent`), counted in the turn's
`slack_beyond_kept` and one log line; a failed probe decides nothing, and no other probe,
`conversations.replies` call or day listing for the channel's absent copies is sent that
turn, while a channel error on it ends the channel's legs as on any call. Each channel's
answers are kept for the turn (`_Window`: the ts below which Slack returned nothing, the
oldest ts it returned to a listing or a probe, and a failed probe), so one probe answers
every older copy of the channel, and none is sent for a copy that starts after a message
a listing returned. For a copy that ends below the oldest message the last completed
walk saw, the probe goes before the `conversations.replies` call or the day's listing,
which would learn nothing (`_settled_unasked`). A stored channel-day whose first message
is older than every message the turn's listings returned is not written again on the
messages listed, nor removed when its listing shows its parents, unless the probe finds
older history (`_day_held`): on the day where Slack's history ends, its earlier messages
are past that history, not deleted. It is written again (or removed, when only its
parents are listed) when a stored message at or after the oldest message Slack returned
is not shown, read from the stored turn map: Slack deleted it, or the opt-out reaction or
a rule drops it, and the next day the whole day may be past Slack's history, where that
change could never be seen. The rewrite holds only what Slack shows, so the earlier
messages go with it, as they do when the turn map cannot be read. A removal on what
Slack returned (a thread read empty, a channel-day whose first message Slack still
returns) and a stopped channel's removals are not guarded. A completed walk records on the channel's entry the
oldest message it listed (`oldest_seen`) and how many stored copies below it Slack no
longer returns (`beyond_api_window`; below the highest top the walk listed from,
`walk_top`, when it listed nothing, since leg 1 lists the days above); list and inspect
serve both per channel, beside the `read_floor`, for the entry made for the item's
`read_from`. The guard cannot tell a deletion from the history limit: under Slack
message retention every copy past Slack's cut-off is kept, as is a deleted thread older
than every message Slack returns, until an exclusion rule, Loom's retention, a privacy
removal or a re-import removes it. The notice says so ("unless it is older than every
message Slack still shows"), and the guide tells an admin to set the source's retention
to Slack's.

Reply edits do not change a channel's history, so two rounds read the stored threads with
replies again (`_recheck`, at most 60 a turn): the recent round (a last message in the
last 7 days) every 20 hours and the older round at least 5 a turn, every 7 days. Each
turn's quota is the round's threads left over the turns left in its target, measured from
the turns' own spacing (`_quota`). Each round keeps marks of its progress, from which it
serves the time before which every reply edit of its threads is reflected
(`slack_reply_edits_reflected_at`, `slack_old_reply_edits_reflected_at`). A round skips a
thread inside the walk floor that started below its channel's `oldest_seen`: Slack
cannot answer for it.

A stopped channel's documents (private, shared or deleted) are handed to `privacy_remove`
500 a turn, unheld first, with cause `channel_change` (or `store_deleted` for a deleted
one); the entry's `removal` reads `done` once a turn finds none left. Held documents are
deferred, and at a hold's release the `channel_change` evaluator
(`server/knowledge/app/slack_release.py`) cancels a removal whose channel was read again
after it stopped, and removes the rest; a `store_deleted` removal is always removed.
Without readable holds nothing is removed and the next turn finds the same documents
again. A channel removed from the source has its documents retired, restorable.

A turn's Slack calls use at most `SLACK_TURN_SHARE` (a quarter) of the pass's start
window: the channel checks and leg 1 stop with half the share left, the reply rounds
with a quarter left, and the walks take the rest. Writes count against the turn's
`knowledge_source_sync_documents_per_turn` like any source's. One channel's failure ends
its legs, not the turn's, and the turn's state (cursors, rounds, purge queues) is written
however the turn ends. Names come from `users.info` through a per-process cache (6 hours,
10,000 members), never stored beside the token.

A Slack turn never sets `TurnResult.full`: no single listing covers the source, since each
channel's walk is its own and resumes across turns. It writes `full_listed_at` as the
oldest finished walk's start of the channels its walks read (`slack.walks_read`: a
channel item or one the follow item reads, whose last check read it `ok`), and the turn
that moves it dates the source's last complete listing (`last_full_at`) at its own end,
as a full turn that completes dates it for most other kinds, and a complete turn that
ends a repository's full listing once every repository has had one dates it for a
[GitHub source](#a-github-source). It sets `TurnResult.unserved` at its end, which says
whether it served the request: a plain request once leg 1 ran, a full one
(`sync_now(full=true)`) once the walk of every readable channel that did not fail this
turn started after it. A turn stopped short, or one in which every readable channel
failed, serves neither. `complete` is a served turn in which no channel failed, so a
failed channel still holds the stamp and retirements. The generic rule would never
settle a request while one channel lacks the app.

### Governance on a Slack turn

A Slack turn starts behind the [sync gate](source-governance.md#the-sync-gate) like every
served source's: when the namespace's legal holds, the source's controls, its exclusion
rules or the namespace's speaker suppression cannot be read, nothing is listed or written
and the source reads `blocked`. The turn takes the bound gate (`source_gate.current()`),
its held set and its cut-off, and fails `gate_missing` before any request when none is
bound. Of the four it reads only the legal holds again, by address: before each of its
purge calls and before it writes a thread without its messages past retention, and an
archive import's judgement of such a thread reads them too, its preview's included
([older versions and originals](legal-holds.md#older-versions-and-originals)). A write a
[keep-out entry](speaker-erasure.md#legal-holds-and-release) hits also reads the legal
holds, at that write. A token that lost `reactions:read` while an opt-out reaction is set
ends the turn `credential_invalid` before any read, since every listing would then answer
no reaction.

Each listed thread parent is admitted in one order before anything is fetched:

1. The opt-out reaction on the first message: the thread is not read, and a stored copy
   is removed through `privacy_remove` with cause `optout` (deferred while held).
2. The gate's check of the listing (`slack_domain.listing_meta`): the retention cut-off
   on the thread's last message, then each rule, on the first line, the parent's author
   and the repliers Slack lists, the thread's ts, and for an `author` rule who wrote the
   parent (its member id, else its bot id, the same whether a name was looked up or not;
   and whether a bot, app or webhook wrote it) and for a `container` rule its channel id.
   A thread a check keeps out is recorded with `Gate.kept` and not fetched; a stored copy
   a rule now matches is the governance worker's to remove, through the stored-item hook
   below. A `min_length` rule is decided before the write, on the rendered text
   ([field rules](#where-a-kind-checks-a-field-rule)).
3. Names and emails (`users.info`) are read only for threads that will be fetched, and
   only when a rule matches people by email or name; such a rule makes the turn read the
   replies first when the listing does not name every replier. When a name cannot be
   read the thread waits (`participants_unreadable`) rather than pass a rule unchecked.

A thread the gate admits is written without its messages before the cut-off, unless a
legal hold covers it; when the stored copy held such a message, the purge of its older
versions is owed before the write in the source's governance row (`purge_owed`), where
the governance worker runs it and keeps it through a hold, rather than queued as other
rewrites that lost content are; a purge that cannot be owed leaves the thread unwritten
for a later turn. One with no message left is removed with cause `retention` (`optout`
when its first message carries the reaction). A stored thread no read reaches is cut by
the governance worker ([source
governance](source-governance.md#retention-and-its-scope)). A channel-day is never cut
this way: it is checked whole against the cut-off, then message by message (`_Drops`): a
message with the opt-out reaction is left out at once; one a rule matches is left out at
once unless the stored day may hold it and the rule is younger than the hour in which its
writer may cancel it, in which case the day waits for the next turn. A day whose every
message is left out is removed (cause `optout` or `rule`). The walk lists no day before
the cut-off's. A reply round reads a stored thread again only when its stored listing
still passes the gate, and removes it when the re-read shows the reaction.

**Threads no person wrote in.** With the source's bot thread rule on
(`Controls.bot_threads`, set with `knowledge.source.update` and `bot_threads`), a thread
the gate admits is not written when every turn of its render has author kind `bot`, unless
the rule keeps its channel, by its id or because the channel's name starts with one of the
rule's prefixes, or one of its messages is by an author it keeps, named as
`exclude_authors` names one (`_bot_only`). The name is the one the turn's channel lookup
stored in the channel's entry before any leg reads the channel (`_Turn.channel_name`), so
the rule follows a rename from the next turn; a channel whose entry holds no name (an
archive import's channel the source does not read) matches no prefix, never through the
channel id a title falls back to. The render is the copy's: without the messages
past the retention cut-off, unless a legal hold covers the thread, and without those of
the excluded authors. A reply round checks the opt-out reaction first. The turn counts
each such thread in `skipped` and in `bot_threads_left_out`. A stored copy of one is
removed when the thread is next read, by a listing that sees it changed or by a reply
round, with cause `excluded_author` and the entry `bot_thread`
(`slack_domain.BOT_THREAD_MARK`) as its rule id. No pass removes the stored copies when
the rule changes. A thread left out with no copy is kept in the sync state at its
revision (`slack_bot_threads_left_out`, a map keyed by document, so under the Postgres
authority a turn writes only the entries it changed), under a digest of the rule's
channel and author lists, `exclude_authors` and the retention days
(`slack_bot_threads_lists`). The digest leaves the prefixes out: whether one keeps a
channel turns on the channel's current name, which a rename changes with no change to the
rule, so every listing checks the rule's channel keep again instead
(`_left_out_unchanged`), and that check is also what takes a thread back once a prefix is
added. A later listing at that revision, by leg 1 or by the daily walk, leaves the thread
out again unread unless the rule keeps its channel by then; a reply moves the revision, so
the thread is read and written once a person replies, and a listing at another revision or
of a stored copy drops the entry. So does a listing of a thread a
legal hold covers that started before the retention cut-off, since the hold keeps the
messages the cut would remove, unless the rule left the thread out while a hold kept
those messages in its render: that entry is stored as `{"revision": ..., "uncut": true}`
and holds while the hold covers the thread and after it ends, since the cut then keeps
only some of the same bots' messages, which the rule leaves out as well. Without
retention a hold changes nothing and the entry holds. An entry is kept while its thread
starts at or above its channel's walk floor (`_walk_floor`), the lowest a listing
reaches; the entries of a channel the turn did not resolve (a followed channel
whose follow listing failed) are kept as they were. The map holds at most
`knowledge_source_max_documents` entries, the threads that started first dropped first and
counted in `bot_threads_forgotten`. The turn applies the rule only once every live process
runs migration 415 (`BOT_THREADS_MIGRATION`), and until then a released hold keeps
(`keep`) the copies it deferred under the rule. It applies the prefixes only once every
live process runs migration 561 (`BOT_THREAD_PREFIXES_MIGRATION`), and a released hold
judges a deferred copy by the same rule, reading the channel's name from the source's
own sync state, a mirrored source's under its mirror and id, and keeps the copy (`keep`)
while that state or its channel map cannot be read; a mirror's copy is judged by the rule
of the source in the namespace the mirror serves.

**Retention returns.** A thread removed for retention that gets a new reply is new
content, but the walk never lists the days before the cut-off again. With retention set,
a round reads again, about once every `RETURNS_ROUND_S` (7 days), each day whose Slack
documents the source removed for retention (`slack_removals.retention_removed_days`, over
`loom.document_removals`, whose records are kept 120 days): one history read per day, at
most `RETURNS_PER_TURN` a turn, paced by the turns' measured spacing. A parent whose last
reply is past the cut-off and of which Loom holds no copy is handed to the thread path,
where the gate admits it and it is written as a new item. The round only admits; its
cursor lives in the sync state as `slack_retention_returns` (`after`, `started`,
`prev_started`). A thread Loom never held is never read this way.

**Hooks.** The governance worker's stored sweeps and a rule's preview read Slack copies
through two hooks registered in `server/knowledge/app/source_rules.py`:
`STORED_ITEM_META["slack"]` (`slack_domain.stored_item_meta`, from the stored metadata
and turn map) and `STORED_PART_METAS["slack"]` (`slack_domain.stored_part_metas`, one meta
per message of a channel-day), so a rule empties a stored day whole (`matches`) or
shortens it (`partial`). A thread's first line comes from the stored text's first turn,
never from metadata; a message past the text the sweep reads counts unchecked for a
`title_contains` rule (`text_not_read`). An `author` rule reads a stored thread's
starter, and each stored message's writer, from the turn map; a thread whose first turn
is not its parent (retention's cut or a speaker's suppression left the parent out)
names no starter and is unchecked (`no_author`). A `container` or `min_length` rule
judges a channel-day whole.

**At a hold's release.** The `("slack", "optout")` evaluator in
`server/knowledge/app/slack_release.py` removes a deferred opt-out removal while the
source's reaction is still set, or when the source is gone or no longer active, cancels
it once the reaction was cleared, and keeps it waiting while the controls cannot be read.

### Archive import

An archive import loads a Slack workspace export, held as upload parts of at most
`knowledge_upload_max_bytes` each, into the addresses live sync writes. A namespace admin
records one as a job with `knowledge.source.import_archive` and its dry run, and the
source's sync turns preview it: what the import would write, and why each message or day
file it leaves out is left out. A previewed job writes nothing until a namespace admin
confirms its preview; the source's turns then import it, writing each planned document at
the address live sync writes. The op writes a job, and a turn reads one, only once every
live process runs the migration that brings the job table, the rule that reads a job's
state, the hold on a job's upload parts and the guard that keeps live sync off an imported
copy. The server CLI's `loom knowledge source import-archive` runs the whole flow for a
person ([guide](../guides/slack-channels.md#import-older-history)): it reads the source's
kind and jobs from `knowledge.source.inspect` and stops on the source's open job, as the
dry run checks it before the org's job cap that the job counts toward, then reads the
limits and that cap from the op's probe, all before it uploads anything; it then uploads
the export in 32 MiB parts, sends the dry run, follows the preview, and confirms it by the
source's name with the job's own `preview_sha256`. Its `--job`, `--cancel` and `--undo`
pick up, stop and undo a job.

**The op.** `server/knowledge/app/archive_import.py` serves four modes, `dry_run` with
`upload_ids`, `confirm` with `preview_sha256`, `cancel_job`, and `undo_job` with `dry_run`
or with `confirm` and `preview_sha256` (the undo, below); a call sends exactly one
(`MODE_REQUIRED`, `MODES_CONFLICT`), and a confirm, a cancel or an undo nothing else. An
import refuses before it writes anything, in this order:

1. The fleet gate: 503 `rollout_incomplete` until every live process runs the job table's
   migration.
2. The mode. A dry run with no `upload_ids` is a probe: it answers 503 `busy` while the org
   is at its job cap, else 422 `MODE_REQUIRED` with `max_bytes` and `max_parts`, so a
   client learns both before it uploads.
3. The source's kind: only a chat source imports (`ARCHIVE_KIND_UNSUPPORTED`).
4. The upload parts, read in one batch: each must be the caller's own upload in the
   source's namespace (else 404, with the same body for another writer's, another
   namespace's or an unknown id) and unexpired (409), as an ingest checks its upload.
5. The export's size against `knowledge_source_archive_max_bytes` (`ARCHIVE_TOO_LARGE`).
6. Under the org's claim and then the namespace's sources lease, the order every writer of
   a job takes them, with the source read again (`SOURCE_REPLACED`): the source's one open
   job (409 `IMPORT_IN_PROGRESS`, naming it) and the org's active jobs against
   `knowledge_source_archive_jobs_max_per_org` (503 `busy`, retry in 60 s). A state this
   build does not know counts toward both. A claim held past 5 s answers `busy` too.

A dry run then cancels the source's previewed jobs nobody confirmed (reason
`superseded`), writes a `previewing` job and its `preview` decision, asks the source for a
turn and audits `knowledge.source.archive_import.preview`. The job has no expiry until
its preview ends; from its insert it holds its parts. A cancel writes a `cancel` decision
on a previewing, previewed, queued or running job of the source, asks for a turn when the
worker must stop it (a previewing or running job), and audits
`knowledge.source.archive_import.cancel`; an undo that waits or runs answers 409
`undo_not_cancellable`, and a job in any other state is answered as it is. A job of
another source, an earlier source of the name or another namespace answers as an
unknown id.

A confirm names the source in `confirm`, else 422 `CONFIRM_REQUIRED` with the job, and
sends the `preview_sha256` of the source's newest previewed job. Another hash, none, or a
preview that expired, was superseded or was cancelled answers 409 `preview_stale` with
the job as it reads now, its current counts included, and writes nothing. Under the org's
claim and the sources lease the confirm checks the hash again, the source's other jobs
(409 `IMPORT_IN_PROGRESS`, as for an undo under way) and the org's cap, which the job
counts toward from its confirm. It then writes the `confirm` decision with the deciding
principal and the hash, asks the source for a turn and audits
`knowledge.source.archive_import.confirm` with the preview's documents and messages. The
job reads `queued`, and the answer carries `confirmed_by` and `confirmed_at`. A confirm of
a hash already confirmed, two sent at once included, answers the job again with no row,
turn or audit. `knowledge.source.inspect` lists up to five of a chat source's jobs in
`archive_imports`, newest first, to the namespace's admins, and `[]` to anyone else: of
the 20 newest, which the open-job check reads too, its open job, a preview waiting for its
confirm and those that last moved (their row, a confirm or an undo). An older job an undo
moves stays listed while the undo runs and once it ends, so whoever follows it, and an
import that checks for an open job before it uploads, finds it; undos of older jobs never
push out a preview that can still be confirmed. A source's removal writes a `cancel` with
reason `source_removed` on each of its open and previewed jobs under the sources lease. A
job in a state this build knows then reads ended at once and frees its parts (a job whose
undo waits or runs reads the ended state under the undo); a job in a later build's state
is ended by that build. A failure there is logged and the removal goes on, and a job it
left open stalls after seven days.

**The preview.** After its live legs, a source's turn runs the archive leg
(`server/knowledge/app/archive_leg.py`) on the source's oldest `previewing` job, with the
turn's own channel statuses (`source_sync_slack._ArchiveSide`). The live legs write first,
so a copy they hold wins.

The leg first settles the source's jobs no leg drives again:

- a cancelled preview or run ends `cancelled`;
- a stalled import ends `failed` (`job_stalled`);
- a stalled undo gets back the ended state it started from.

The job then waits, paused (`screen_unavailable`), until every replica runs the secret
screen. A walk that stopped in a channel the turn cannot settle pauses there
(`state_unreadable`) before the export is opened.

The leg reads the export's member list and `users.json` before anything else:

- an export of another workspace ends `refused` (`archive_wrong_workspace`), with no
  channel's day file read;
- an export this does not read (no `channels.json`, a list or day file that is no JSON
  list, a broken ZIP) ends `refused` with `archive_unreadable` and its reason;
- stored parts that are gone end the job `failed` (`archive_parts_missing`).

Each of these endings logs one warning with its code and reason.

Each channel of `channels.json` is admitted by the turn's statuses:

- one the source does not read live now (not held, or followed and waiting for its
  notice) is `not_read_live`, with its `live_status`;
- one the turn could not settle is `state_unreadable`;
- a private, shared, deleted or archived one, or one without the app, takes its status,
  and so does a public channel a private source holds (`channel_public`) or a group
  direct message (`not_a_channel`).

Those, the channels the request leaves out (`outside_request`) and every direct, group and
multi-person conversation (`conversation_not_read`) are counted as day files from the
member list and never read.

An admitted channel's day files are read twice. The first pass builds its thread index:
each thread's root day apart from its reply days, keeping only the threads that cross
days, and the day files holding messages of another UTC day than their own. The second
plans its documents: each thread whole at its root's day, and each UTC day's messages
outside any thread as the channel-day. A day's threads take their replies from other days
through the index, each other day file read once for all of them. A channel-day takes its
messages from every day file holding them, so an export cut at another midnight than
UTC's still gives the channel-days live sync writes, at their addresses.

Each planned document meets, in order:

- the floor: a thread at or after the channel's read floor, and any message of the
  floor's UTC day or later outside a thread, is `live_window`;
- the held address: a copy there is `exists_live` or `already_imported`;
- live sync's rules, with nothing recorded: the exclusion list (`excluded`), the bound on
  one item's messages (`too_large`), the opt-out reaction (`opted_out`, a thread whole or
  a day's message), retention (`retention`, by the message for a thread), the source's
  rules (`rule`), the authors it excludes (`answer_app_post`, each message, so a
  thread such an author started keeps the replies others wrote) and its bot thread rule
  (`bot_thread`, a thread whose every message left is a bot's, unless the rule keeps its
  channel, by its id or by the name the source's sync holds for it, or one of its
  authors);
- the namespace's keep-out entries (`excluded: person`, by the message);
- the source's refuse policy on the text the write would store, without the boilerplate
  the source's profile strips (`secret_refused`); a detector failure holds the text, as a
  write's screen does, so the item stays planned;
- the room the source's document bound leaves (`knowledge_source_max_documents`, less
  the copies it holds: `source_full`), then the room the org's documents limit leaves
  (its own limit, else `org_default_max_documents`: `org_full`), the org's count read
  once a leg.

A reply whose root the export lacks is `root_not_in_archive`, and so is a reply on another
day than a root in a day file past the reader's bounds. A name a rule compares that cannot
be looked up pauses the job (`participants_unreadable`). Messages count as live sync
writes them, so the figures add up: `messages` is the messages skipped plus those planned,
and `not_read` the day files never read. A thread's `retention` count and its write take
one cut-off: where the retention cut-off would leave a part of a thread that started
before it and that the turn's held set does not cover, the leg reads the legal holds by
address once as it judges the thread
([older versions and originals](legal-holds.md#older-versions-and-originals)), a thread a
hold covers there is planned whole with none of its messages counted `retention`, and the
import's write renders from that answer. Holds that cannot be read there fail the job's
turn.

The leg saves its counts and position on the job row at most every 10 seconds and at each
stop. A channel's index goes on the job's `index` row, so a later turn resumes without
reading a day file twice for its index; the leg encodes and decodes that row in a worker
thread. `days_read` of `days_total` shows the progress before any message is counted.

The preview ends `previewed` with `preview_sha256`, a hash of the request and its counts,
and an expiry 24 hours later, while the job holds its parts. Other endings and stops:

- a leg failing five turns in a row ends the job `failed` (`leg_failed`);
- a cancel stops it at the next day file, its counts kept;
- a channel whose status changed since the walk stopped in it starts the preview over;
- a new pause asks for one more turn, so an error that passes costs a request gap.

**The import.** A turn's leg takes the source's oldest job that reads `previewing`,
`queued`, `running`, `undo_queued` or `undoing`. A queued job starts first: its row reads
`running`, with its counts and position reset, so the import's figures are its own beside
the preview's. The import walks the export as the preview does, in the same order (the
channel-days each day file plans, then the threads rooted on that day), under the same
rules, and writes each document they keep by live sync's own write of a thread or
channel-day (`_ArchiveSide.write`): class `imported`, the sync worker's actor, the
source's tag, the names the export holds and the job's id in `source_import_job`. A
member-access source's private channel is written in the namespace's mirror with the
access list of the channel's members, as its live copies are. Each write reads the
address's head first, under either storage authority: a copy this job wrote counts as
written with no second write, and takes no room again, which makes a resumed day file
exact; any other copy holds the address (`exists_live`, `already_imported`), and a copy
another writer holds refuses it (`write_refused`). A write the source's refuse policy
stops counts as `secret_refused`, one the store or the source's rules refuse as
`write_refused`, and one past the org's documents limit as `org_full`, as is every later
document of the leg, and the import goes on. The leg saves after each day file it wrote
from, so the checkpoint names the last day file whose writes all returned. A killed
process or a failed turn walks again the day files since the last save, and writes none of
them twice, since each write reads the address's head first. A turn's leg writes at most
`ARCHIVE_DOCUMENTS_PER_TURN` (2,000) documents, checked at each day file, an allowance of
its own beside its leg time: it never takes from the pass's document bound, which the live
legs and the request turns share. It then asks for the next turn. A channel whose status
changed since the walk stopped in it starts the walk over, which skips that channel whole:
the documents the import wrote there stay, carrying the job, so an undo finds them, but
leave the job's `documents`. The import ends `done`, with `changed_channels` naming the
channels whose skip reason moved since the preview; a cancel ends it at the next day file,
and what it wrote stays. A cancel can read a job queued, and answer it cancelled, while a
leg starts it, so the leg reads the decisions again once its row reads `running`, and the
import's first day file reads them too: a cancel found then ends the job before it writes.

**Keep-out entries.** A document the import writes passes through the namespace's
keep-out entries as a live write does ([speaker erasure](speaker-erasure.md#suppression)):
an entry's messages are stored as the placeholder turn, and each is counted once as
`excluded: person`, a count that names no one, however the document then ends, a refusal
of the secret screen included. A document an entry erased whole stays out while its text,
stripped by the source's profile, still writes one of the person's forms, as the write
refuses it, and the messages the earlier rules left in it count `excluded: person`. The
preview counts them by the same function that shapes the stored text
(`discussion_writes.as_stored`: the entries, then the profile's strip rules), with nothing
written, so a preview and its import agree. Under an entry the leg looks up every person
a document shows before it counts the entry's messages or writes it, since an entry may
name a person by email or name alone: a member name the turn cannot read pauses the leg
(`participants_unreadable`) rather than write their messages. A legal hold on the
document keeps it whole and counts nothing kept out. An entry removed later brings no
message back: the stored copy holds the placeholder, and a second import of the export
counts its documents `already_imported`.

**The undo.** An undo removes the documents a job wrote that nothing has written since.
`undo_job` with `dry_run` names a job that ended `done`, `cancelled`, `failed` or
`undone`, and counts its documents whose newest version still carries it: the sync
worker's copies under the source's tag and the address prefix of the export's workspace,
with the job's id in `source_import_job`. One aggregate over the prefix's key range of the
documents table answers the count and the preview hash over the job, the source and the
sorted addresses, the hash `source_controls.preview_sha256` gives for them
(`archive_imports.undo_figures`). The dry run stores both on the job's `undo_preview`
decision with an expiry an hour later, replacing the older one, and audits
`knowledge.source.archive_import.undo_preview`; a count of zero stores no hash, so no
confirm matches it. A job still open answers 409 `IMPORT_IN_PROGRESS`, a stalled one
`job_stalled` (the source's next turn ends it), and one that still reads as its preview's
outcome (`previewed`, `expired`, `superseded` or `refused`) `not_imported`; a job that
ended is counted, as 0 when it wrote nothing. Under the Postgres authority, while a
document under the prefix still waits on its publication to ClickHouse, the call answers
503 `publication_pending` and counts nothing, so a count reads each address at its newest
version.

A confirm names the source in `confirm`, else 422 `CONFIRM_REQUIRED` with the stored
count, and sends the stored hash before it expires, else 409 `preview_stale`; neither
counts anything. It then counts once more at the preview's `as_of`: 409 `nothing_to_undo`
when no document is left, `preview_stale` with the new count when the hash moved. Under
the org's claim and the sources lease it checks the stored hash, the source's other jobs
and the org's cap again, writes the `undo` decision with the deciding principal and the
hash, asks the source for a turn and audits `knowledge.source.archive_import.undo`. The
job reads `undo_queued` and counts toward the org's cap until the undo ends. A confirm of
the hash an undo already took answers the job again and writes nothing, as a repeated
import confirm does. A dry run or an undo is decided after the job's last undo, even on a
replica whose clock lags, so a dry run after an undo offers its hash again even when its
addresses and `as_of` are the same. Nothing stops an undo: importing the archive again
brings its documents back.

The leg marks the undo taken up, with the ended state the job came from and when the undo
started, then pages the job's live copies in address order, 1,000 at a time, and retires
each at the revision its page read (`knowledge.delete` with `expected_revision`,
restorable by `knowledge.restore`): a copy live sync wrote again since is kept, and so is
a copy a legal hold covers, which is counted. The undo writes no removal record: the job
holds who decided it and its figures. Each removal spends one of the leg's
`ARCHIVE_DOCUMENTS_PER_TURN`, never the pass's document bound, and the leg saves its
figures and position after every 100 addresses, so a killed process repeats one batch at
most. Past the last copy the undo waits until no document under the prefix owes its
publication (`publication_pending`). A new wait asks for one turn a request gap later
(`knowledge_source_sync_request_gap_seconds`), since its own last removals are usually
still owed then, and a wait that persists is left to the sync passes, as an import's
pause is. It then ends `undone` with its figures counted again from the store:
`removed` from the job's tombstones since the undo started, whatever removed them,
`held` from the copies still carrying the job, and `rewritten` the rest of the confirmed
count. A failing undo is tried again next turn; five failing turns in a row, or seven
days with no progress, give the job back the ended state it came from, with the undo's
`outcome` `failed` or `stalled`, and another undo may follow, as one may after an undo
that a hold kept documents from.

The job answers `undone_by` and an `undo` block: the newest dry run's count (`documents`),
with its hash and expiry while a confirm may still use them, and the last undo's own
count (`confirmed`), its `removed`, `held` and `rewritten`, and its `outcome`. A dry run
after an undo counts again, so `documents` can differ from `confirmed`.

Every end a leg writes (`done`, `cancelled`, `failed`, `refused`, `undone`) is audited as
`knowledge.source.archive_import.ended` with its state, error and counts (an undo's with
its figures), and counted in `loom.knowledge.archive_import.jobs` and
`loom.knowledge.archive_import.job_seconds`. A previewed or queued job that a cancel ends
at once is audited by the cancel (`knowledge.source.archive_import.cancel`) alone, an
open job that the source's removal ends by the removal alone, and neither end is counted
in those metrics.
An import counts the messages each save of its job row adds, by outcome and skip reason
(`loom.knowledge.archive_import.messages`), and the documents it wrote
(`loom.knowledge.archive_import.documents_written`), so a day file walked again after a
stop that saved nothing is counted once; a walk started over, for a resumed channel whose
status changed, counts its day files again. A source whose latest job failed in
the last seven days, with no decision on the source since, is among `ops.incidents`'
failing sources as `archive_import_failed`, listed to the namespace's admins alone, as
`knowledge.source.inspect` lists jobs; a new dry run clears it. The org's failures are
read at most every 30 seconds per process, a failed read held as long
(`archive_import.failed_in`), with the source registry and the namespace directory read
once each, so a source no longer registered, registered again since or in a deactivated
namespace raises none; the admin filter then runs for each caller
(`archive_import.administered`). An export this does not read ends `refused`, never
`failed`, so the person's own file raises no incident.

One leg runs in a process at a time, whichever concurrent sync or request worker turns
ask, so a process holds one leg's memory at most: two upload parts, one day file and its
parse tree, the channel's thread index and 64 MiB of parsed day files kept to gather
replies. A sync pass gives its turns, the mirrored sources' among them, 300 seconds of leg
time in all, which they spend in common (`source_sync.ARCHIVE_LEG_MAX_S`), and a request
worker pass 30 (`ARCHIVE_PROMPT_LEG_MAX_S`), so a sync request's turn still starts within
a minute behind an import; the pass's own end stops a leg too. A leg that finds the
process's slot taken, its pass's leg time spent or the pass ended does no work and asks
for a later turn. A leg that stops with work left asks for the next turn once it leaves
the slot, and a request that turn settles leaves no idle hold (`TurnResult.continues`), so
the request worker starts it after the request gap. A request the namespace's sources
lease refuses is logged and leaves the job, its position saved, to the next sync pass.

**Jobs.** `loom.knowledge_source_archive_imports`
(`server/knowledge/store/archive_imports.py`) holds one `job` row per job, one row per
decision a person makes on it (`preview`, `confirm`, `cancel`, `undo_preview`, `undo`),
and an `index` row with the thread index of the channel the import reads and its day
files holding another UTC day, which no job read returns. Each row key has one writer, so
a progress write never replaces a decision.
One rule reads a job's state from these rows (`archive_jobs.effective_state`): it folds in
the decisions the worker has not acted on (a confirm on a preview reads `queued`, a cancel
of a run `cancelling`, an undo `undo_queued`), expires an unconfirmed preview 24 hours
after it ended, reads a job waiting on the worker that has not moved for seven days as
`stalled`, and ends a job at once on the cancel a source's removal writes. A state a
later build writes counts as active, open and holding until it stalls
(`archive_jobs.is_active`, `is_open`, `holds_parts`). `archive_import.require_fleet` is
the gate for writing a job: it refuses until every live process runs the table's
migration. A namespace erasure deletes its jobs, and a user erasure blanks the user's name
on the decisions they made (`archive_imports.delete`).

**Upload parts.** The originals sweep keeps the upload parts of a job that is
previewing, previewed and unexpired, queued, running or cancelling
(`archive_imports.ARCHIVE_HELD_SQL`, in both storage modes, since the job table is
ClickHouse's), so a job outlives its uploads' expiry: `knowledge_upload_ttl_seconds`
bounds only the time from an upload to its dry run. The hold ends when the job ends, or
once it has not moved for seven days.

**Archived copies and live sync.** A copy an archive import wrote carries the job's id
in its metadata (`source_import_job`, set only by the sync worker), which `every_copy`
reads back as `import_job`. Live sync never reads such a copy again item by item: the
reply rounds and the below-floor thread checks skip it, and its day stays out of the
turn's day map, so the walk floor never drops to it and no listing rewrites or retires
it from a partial answer. A `store_deleted` removal of it that rests only on the API no
longer returning an old message is dropped and counted, and the turn logs the count. A
message Slack shows deleted (its tombstone, or a thread it returns with nothing left to
write) removes it as it removes any copy. Evidence about the channel still reaches it: a
channel turned private or shared has its archived copies removed with the rest as
`channel_change`, a deleted one as `store_deleted`, at most
`CHANNEL_REMOVALS_PER_TURN` (500) a turn, and a channel dropped from the source has them
retired. The opt-out reaction, a later exclusion or rule, the retention sweep (by the
messages' own time, which the copy keeps), privacy removal and an admin's delete reach
them as they reach any copy. A live write of the address drops the key, and the address
is live sync's from then on.

### A revoked token

A token Slack refuses with `token_revoked`, `account_inactive` or
`team_access_not_granted` is one whose app was removed, whose bot user or workspace was
deleted, or that its workspace no longer lets in (`source_revocation.REVOKED_CODES`;
`slack.TokenRefused.code` carries the word). The first turn so refused writes
`revoked_since` to the sync state, and each later one keeps it. A turn whose `auth.test`
passes, or that is refused with any other word (`invalid_auth`, which a call from outside
the workspace's allowed IP ranges also gets, or a missing scope), clears it and
`revoked_purged_at` (`domain.revoked_clock_cleared`): the refusals are no longer
consecutive revoked ones, so a token that alternates never purges. A turn with no answer
about the token (a rate limit, a 5xx, a network error) leaves them.
`knowledge.source.rotate` clears them under the sources lease as it stores the new
credential, for every kind.

A refused turn ends `credential_invalid`, and `credential_revoked` once `revoked_since` is
24 hours old (`REVOKED_AFTER`). Neither status is passed, so the failing-sources read of
`ops.incidents` lists the source, and the pass counts the turn as a refused credential.
`sync.revoked_purge_at` is `revoked_since` plus `knowledge_source_revoked_purge_days`,
derived as the source is read, so a changed setting shows at once.

Once `revoked_purge_at` has passed and `machines.fleet_at(REVOKED_PURGE_MIGRATION)`, each
refused turn reads the source's live copies (`every_copy`, the ones a hold already
deferred left out) and hands them to `privacy_remove` with the cause
`credential_revoked`, unheld ones first, 200 a call (`PURGE_SLICE`), until the pass
bound. Each call runs under the namespace's sources lease after reading the source and
its sync state again, without the maps keyed by document: it removes nothing once the
source is gone, holds another credential, items or config (`sources._moved`), or its
stored `revoked_since` changed, so a rotation's write and a purge never interleave. The
removal records first, tombstones through the document funnel, writes the
`knowledge.document.removed` and `.deferred` audit rows and leaves the versions and
copies to the purge worker; a held document gets a `deferred` record. Only live copies
are handed: a copy the source had already retired, such as a document of a channel
removed from the source, stays restorable through `knowledge.restore` until its restore
window ends, and `knowledge_retired_purge` deletes its versions 90 days after it was
retired.

The first turn that finds no live copy left but deferred ones, with `revoked_purged_at`
unset, writes one `knowledge.source.copies_purged` audit row in the source's namespace
(`removals.COPIES_PURGED`, its subject built by `removals.receipt_subject`): the source's
name, id and kind, the cause, the mechanism `revocation`, the records of the cause
changed since `revoked_since` in states `removed` and `purged` (`removed`) and
`deferred` (`deferred`), and `done_at`. The row is stored whole, and any caller but one
with no principal whose read is not narrowed to an audience reads its counts as `null`,
as a rolling source's receipt ([revocation of a rolling
source](source-governance.md#revocation-of-a-rolling-source)). Right after the row it
sets `revoked_purged_at` under the sources lease, while the stored `revoked_since` is
unchanged, rather than with the turn's state at its end, so a later failure of the turn
does not lose the mark. A receipt that could not be written is written by a later turn;
only a failure between the row and its mark writes the row a second time.

The release leg's evaluator for (`slack`, `credential_revoked`) removes a released
document while the clock that wrote its record still runs, one that began no later than
the record's `changed_at`, or when the source is gone. It cancels the record once that
clock stopped, whether a newer clock runs or none: a rotation, a passing token or a
refusal with another word came in between, and a newer clock's purge hands the document
again once it is due. It keeps the record while the sync state cannot be read.

A shared Drive source runs the same clock on its token exchange, with
`source_revocation.TOKEN_REFUSED` as the word when the folder store's token endpoint
refuses the credential (`source_sync.open_listing` sets `TurnResult.token_answer`; a
listing's or a file's 401 or 403 is an item's access, never the source's). It reads
`credential_revoked` after 10 minutes, or a quarter of `LOOM_ROLLING_REVOCATION_PURGE_S`
when that is less (`source_revocation.rolling_after`), and then queues the revocation
purge of its copies rather than handing them itself
([revocation of a rolling source](source-governance.md#revocation-of-a-rolling-source)).
It shows `sync.revoked_since` and no `sync.revoked_purge_at`, which is the Slack purge's.
A mirrored source's turn writes its clock to the namespace's sync state, and its
answers show `sync.revoked_since` too, a time alone, as they show `sync.last_full_at`.

### Turns side by side

A Slack source's turns share the pass's concurrency with every other kind's
(`knowledge_source_sync_concurrency`, 4 by default on each process that runs sync turns),
and the upstream budget paces each token's requests across them
([upstream budgets](upstream-budgets.md)). Once the pass's time is spent, the cursor names
the first source of the order that did not start, so every source turns once per sweep of
the rotation.

Past what the turns at once cover in a pass, a source's turns come once per sweep of the
rotation rather than once per pass, its follow times stop advancing, and
`LoomSlackFollowBehind` fires; the remedies are a higher
`knowledge_source_sync_concurrency`, another workers pod, a longer
`knowledge_source_sync_max_pass_seconds`, or a shorter
`knowledge_source_sync_full_interval_seconds` ([sizing](../guides/slack-channels.md#sizing)).
The gauge `loom.knowledge.slack_follow_lag_seconds` (`check`: `walk` or `recent_replies`; `notice_overdue` is the notice wait described above)
reads the oldest follow time of the active Slack sources from their sync state. Under the
Postgres authority the source sync worker reads those times from Postgres after each pass,
since the ClickHouse rows are the first boot's frozen copy. The process that runs the
worker exports that reading while it is no older than twice the longest gap between two
passes' ends: the longer of the sync interval and the idle interval, plus a whole pass.

Rejected: the Events API, which needs a public signed endpoint; the MCP source worker,
which lists no thread as JSON and is never mined; `conversations.list`, which names every
public channel of the workspace.

### Private channels

With `knowledge_slack_private_channels_enabled` on, a `slack` source on a restricted
namespace may read the private channels the app is in (`kind_options.private_channels`,
set at add only). A private channel's audience is its members, which a namespace's
readers are not, so each copy is read by the people the upstream admits, or by the
namespace only on a person's statement that its readers are the channels' audience:

- **Why a restricted namespace.** Only there does reading the namespace need a token that
  names it and a direct grant, so no group grant, inherited grant, wildcard token or
  org-readable rule widens who reads the copies. `namespace.register` takes
  `classification: "restricted"` for a namespace that is not a repository's or a
  tracker's, from a person who would pass the restricted gate at admin once it holds
  (`identity.app.namespace.admit_restrict`), so nobody is locked out of a namespace that
  nothing widens again. The change is journalled as a restrictive governance record. A
  private-channel add is refused on a repository's or a tracker's namespace
  (`restrict_repository`, `restrict_tracker`), whose classification another op writes
  and can set back to standard.
- **One audience per workspace.** A namespace reads either the public or the private
  channels of one workspace (`slack_sources.require_one_audience`, again under the sources
  lease at insert): two sources of one token with two audiences would let a channel's
  copies cross from one to the other.
- **Member access** (`access: "members"`) stores the row as a mirrored source
  (`MIRRORED_ACCESS`), whose copies, sync state and listing rows live in the namespace's
  mirror at addresses ending in `#<source_id>` (`sync.bound_source_uri`; `parse_address`
  strips the suffix). `_turn_of` sends it to the Slack turn before the generic mirrored
  branch. After the channel check, each reading channel's members are read in full
  (`conversations.members`), before any history, in the order of a cycle that goes on
  across turns (`source_sync_mirror.ListsCycle`, as the folder mirror's list reads do)
  until a quarter of the turn's share is spent; a channel the reads did not reach, one
  whose check failed this turn, or one the follow item reads that no follow listing
  showed this turn (the listing failed, or missed it and no lookup settled it), keeps
  its copies' lists, its history waits, and the cycle goes on from the first such
  channel. A followed channel a lookup found the app left is not read, and its copies
  admit nobody at once, as a channel item's the app left. A channel whose check failed,
  that no follow listing showed, or whose members read failed holds neither the cycle
  nor the listing back once its members were last read (`members_read_at`, a
  successful read's time) half of `knowledge_source_acl_stale_seconds` ago or more,
  whatever the sync interval, nor when no turn read them, since none of its history was
  read then, nor when that read found more than `knowledge_source_acl_max_entries`
  members (`members_count`), since its copies admit nobody already: its copies admit
  nobody until a turn reads its members, so one channel that keeps failing leaves the
  others readable. Membership is read at every turn; each member's identity
  comes from a per-process cache whose entries live `knowledge_source_acl_stale_seconds`
  and are read again once half of that passed, so a list does not narrow while its
  members are read again. The members due a read, those with no identity kept first and
  then the oldest read, are read one `users.info` each, or, past `IDENTITY_LOOKUPS`, from
  the workspace's directory (`users.list`, 1,000 members a page) while a read of it is
  under way, when its size is not known yet, or when reading it whole costs less, by its
  size at its last read; the directory read goes on across turns from where it stopped.
  A read stops once past the identities one process keeps (`_IDENTITIES.maxsize`:
  `IDENTITY_CACHE_MAX` unless `LOOM_PROCESS_CACHE_ENTRIES` sizes
  `knowledge.slack_member_identities`), since reading on would evict what the read kept,
  and that size keeps the directory from being read again for `DIRECTORY_TTL_S`. The list holds the confirmed emails of human
  members (`slack.member_access`); a member whose identity is not read yet is left out,
  which narrows the list, and the turn notes it: a channel whose identities do not all
  fit one turn is listed with those read, and wider at the next turn. The channel's entry
  stamps whether the read identified every human member (`members_identified_at`, the
  read's `members_read_at` when it did, left out when it did not), once every stored
  copy holds that read's list: the rewrite below wrote every changed list and no
  publication was owed when the turn read the copies. An audience binding to the
  conversation trusts its list only then
  ([per-item content under an audience bound to a bot](security.md#per-item-content-under-an-audience-bound-to-a-bot)).
  A failed members read marks the channel `unread`; a channel past
  `knowledge_source_acl_max_entries` members is not read (`members_over_limit`) and admits
  nobody without holding the listing back. Either fails that channel alone, a
  [failing container](#a-sources-containers) with the state as its code, and the turn
  only when every channel failed. Then every stored copy of the source,
  searchable or not, is compared with the list the storage authority holds and
  rewritten where it differs (`source_sync_mirror.refresh_lists`, which reads
  `LISTS_READ_BATCH` copies a read): its channel's list read this turn,
  or `unread` for a channel the source does not read (stopped, past the follow limit, or
  no longer an item). A copy the turn hands to removal is left as it is; a copy of a
  channel that is no longer an item admits nobody until a turn retires it, which the
  pass's document bound may leave for later turns. The listing row
  (`mirror_store.record_listing`) carries the start of the turn that began the cycle, and
  is written only once the cycle read every reading channel's members, every changed list
  was written, no members read failed in the turn (once that channel's members were last
  read half of `knowledge_source_acl_stale_seconds` ago, or never, or past the member
  limit, one no longer counts) and no publication was owed when the copies were read nor
  at the end (an owed one keeps the cycle where it was, since a copy the turn did not
  read kept its list). A failed members read moves the cycle on, with that channel's
  copies admitting nobody, and records no listing in that turn. The listing is the
  evidence `source_access.ReadPlan` needs within `knowledge_source_acl_stale_seconds`, so
  a source whose cycle does not complete lets the copies age to admitting nobody rather
  than serve a list that may be stale. The access list stores no `checked_at` of its own,
  since the listing row is its time, so an unchanged list compares equal between turns.
  Mirrored copies are mined only while the source's switch, in its controls, is on: each
  decision is stored in the mirror and read only by the people its item's list admits
  ([per-item decisions](decision-lineage.md#per-item-decisions)).
- **Namespace access** (`access: "namespace"`) keeps the row in the namespace and needs
  `audience_attested`, a person-only option stored as the SHA-256 of its fixed text and
  the time (`kinds.slack.AUDIENCE_ATTESTATION`); the add's audit row holds the hash.
- **Removal on a change of audience.** A private source's channel check answers
  `channel_public` for a channel that turned public and `not_a_channel` for a group
  message, and `channel_external` as for a public source; each stops the channel and
  removes its copies with cause `channel_change`.
- **A channel Slack no longer shows.** Slack answers a bot token's `conversations.info`
  and `conversations.history` of a private channel the app is not in with
  `channel_not_found`, as for a deleted channel, so a private source cannot tell the two
  apart and takes both as the app removed (`not_in_channel`), never `channel_not_found`:
  the channel stops and no copy is removed. A member-access copy then admits nobody; a
  followed channel stops after `ABSENT_LIMIT` syncs, its copies retired and read again
  if the app rejoins. Removing a deleted channel from the source retires its copies. A
  private-channel add refuses such a channel as `not_in_channel`.
- **Who sees a private source's channels.** `knowledge.source.list`, `inspect` and the
  channels and items an `update` answers show each channel per viewer
  ([A private container in listings](#a-private-container-in-listings)): a member its
  channels counted over the copies that admit it, a namespace admin the others by name
  and state alone, and anyone else nothing, with the
  follow item's counts but no pattern and no skipped or overlapping channel's name.
- **The switch and the restriction.** With `knowledge_slack_private_channels_enabled`
  off, or once the source's namespace is no longer restricted (or its classification
  cannot be read), neither a pass nor a requested turn runs a private source
  (`source_sync._readable`).
- **No channel named in the namespace row.** A private source's turn and confirmation
  keep `follow_pending_oldest` as `{since}` alone (`slack_follow.pending_summary`), and a
  mirrored source's namespace row keeps codes and that time, so the notice-waiting
  incident, which a viewer of the namespace reads, and the follow gauge never name a
  private channel; the waiting read admits a shared mirrored Slack source beside the
  namespace-access ones.

Rejected: reading a private channel into a namespace that is not restricted, since any
grant of the namespace would read it; a members list kept from the last turn on a failed
read, since a member who left would keep reading.

## A GitHub source

A `github` source reads the issues of the repositories it names, and the pull requests of
those whose item sets `pulls`, through one installation of a GitHub App that the
deployment's operator creates and installs:

- **The installation.** The credential is the App's id (or client id), the installation's
  id and the App's private key, as JSON (`kinds.github.parse_credential`; no refusal
  echoes a value). Each turn and each probe mints an installation token with no body,
  so the token holds every permission of the installation
  (`github_issues.installation`). An installation that holds any permission other than a
  read is refused, naming each one, and so is one without `issues: read` and
  `metadata: read`, or without `pull_requests: read` while an item sets `pulls`: a
  source never holds a credential that could write. A permission
  whose name has another shape is refused whatever its level, named
  `unrecognised_permission`, since what it grants is unknown. The level of a permission
  beyond read is named only where the answer states it as a string of 1 to 16
  lower-case letters and underscores, as `write` and `admin` are; any other, a value
  that is no string among them, is named `unrecognised_level` after its permission, so
  a refusal holds none of the answer's other text. An add or a rotate is refused
  `CREDENTIAL_REFUSED` with reason `permission_refused` and `permissions`, and so is an
  update that probes, which it does with the stored credential when it adds a
  repository or changes a held one, or gives `private_repositories_attested`. A check
  answers `reachable: false` with the refusal as its summary, and a turn fails
  `credential_invalid`. A source whose items name `boards` or whose kind option sets
  `board_rules` needs `organization_projects: read` as well. Without it, an add, a
  rotate, an update that probes and one that sets `board_rules` are refused 422
  `BAD_CONFIG` with reason `permission_missing`, naming `organization_projects:read` in
  `permissions`, with the refused `permissions` line, and store nothing. A check of a
  stored source that lost it answers `reachable: false` with that line, a scheduled
  probe records `failed` with reason `credential_refused`, and a turn reads no board and
  marks each selected one `no_permission` ([boards](../features/knowledge.md#boards)).
- **Items.** A `repository` item names `owner` and `name`; its `id` is the two
  lower-cased as `<owner>/<name>`, and a sent `id` must name the same repository in any
  case, so `--item repository:o/r` names one. Its ignore lists (`ignore_labels`,
  `ignore_issue_authors`, `ignore_comment_authors`; at most 50 entries of at most 256
  characters each) are stored lower-cased, since GitHub compares labels and logins
  without case. A bot's login matches with or without its `[bot]` suffix
  (`kinds.github.listed_login`), since the issue listing gives it with the suffix and the
  comment and pull request reads without, while `<name>[bot]` never names a person
  `<name>`. An issue or pull request with an ignored label or author is not written,
  and an ignored commenter's comments are left out of its copy. `pulls` (false by
  default, held only when true) writes the repository's pull requests too. `boards`
  lists the numbers of the owner's boards the source reads, stored sorted and each once
  ([boards](../features/knowledge.md#boards)). An added item replaces the held item of
  its repository, so a change of `pulls` or `boards` sends the whole held item with the
  field changed. A change of a list changes every
  issue's revision (`kinds.github.revision`: `updated_at`, then `#` and the first 8 hex
  of the lists' SHA-256), and the turn, which records the digest of the lists by
  repository (`ignore_digest`), then lists that repository whole, so each issue is
  written again. An issue's digest also takes the source's `issue_event_fields` once
  they differ from the kind's default (`kinds.github.revision_digest`), so a changed list
  of history fields lists each repository whole too and writes every issue again; a pull
  request's takes the ignore lists alone (`kinds.github.pull_digest`), since its document
  holds no History, so that listing passes over the pull requests unread. An update that
  changes items asks for a plain sync, not a full one: an added repository is listed
  from its first issue, and one whose lists changed is listed whole, by the turn itself.
  The probe checks every repository: it reads the installation's list as a turn does,
  three pages at most, since each waits for the one
  before at GitHub's documented rate, and one those pages name is read. The others are
  looked up together, as one request's checks, so the probe answers within its bound
  however many there are: one GitHub answers to the token is read, a private one as the
  installation's, since the token reads no other. One GitHub refuses (a 404, or a 403
  that is no rate limit) or answers moved refuses an add `SOURCE_UNREACHABLE` with
  reason `repository_unreadable`, naming each such repository in `repositories`; a check
  answers `reachable: false`.
- **The checklist.** A probe answers one line for each step it ran, in order, in the
  probe's `checks` on a dry run, an add and a check: `credential` (the App's key signs
  and the installation answers), `permissions` (each one the installation holds),
  `repositories` (how many answer), `private_repositories` (none private, `Attested`,
  or `attention` naming each private one no attestation covers), `issues` (how many the
  sample's first page listed) and `mode`, the mode the source reads at as its kind's
  proven words, its terms and, on a check, its card's terms and rung allow, `index` for
  a read-only installation. Each line is `passed`, `refused` or `attention` with a short
  detail that names no key, token, title or issue text. A refusal carries the lines it
  reached in its `detail.checks`. One a step refuses ends at the refused line:
  `permissions` for `permission_refused` and `permission_missing`, `repositories` for
  `repository_unreadable`, `private_repositories` for `private_not_attested` (an add or
  update without the attestation, where a dry run answers `attention`), and `credential`
  for a credential in another form or one GitHub refuses. A rate limit, or a GitHub
  failure that is no refusal, carries only the lines that passed before it, none when it
  met the token's mint. A check answers the reached lines with `reachable: false`.
- **Documents.** Each issue is one `issue_thread` document at
  `github://<owner>/<repo>/issues/<number>`, titled `#<number> <title>` and linked to the
  issue's page, with its comments as turns (`kinds.issues.compose_issue`) and, after
  them, the changes of the fields its source's `issue_event_fields` names as History
  turns ([issue history](discussion-contract.md#issue-history)). Its
  `source_created_at` is the issue's own `created_at` and its revision its
  `updated_at`, to the second. Its tags are `repository:<owner>/<repo>`,
  `state:<open|closed>` and `label:<name>` for each label, beside the managed
  `created:` and `author:` tags; `author_tags` covers issue threads while it is unset.
  Comments are read only for an issue whose listing counts some, or for any changed
  issue while history fields are set, since its first comment page asks its history too,
  newest first in pages of 100, until the bodies read reach the document's byte bound or
  after 50 pages; the ones not read are counted as cut. A page of issues or comments over
  the client's 8 MiB bound is asked again in pages of 25, then 5
  (`github_issues.PAGE_SIZES`), and
  the listing's page after it in one of 100: only a page of 5 over it fails, the
  comments' issue given up as `too_large` and the listing's repository `no_access` with
  reason `too_large`. An issue's revision is its
  `updated_at`, so an edit that does not move it, as a comment's own edit may not,
  reaches the copy at the issue's next change.
- **Pull requests.** GitHub lists pull requests among a repository's issues, and the
  two share one sequence of numbers. A listed pull request is written only while its
  repository's item sets `pulls` and the installation holds `pull_requests: read`, as one
  `issue_thread` document at `github://<owner>/<repo>/pull/<number>` under the same item
  id, `<owner>/<repo>#<number>`, so `uri_prefix: "github://o/r/pull/"` selects a
  repository's pull requests. Its listing names it as an issue's names an issue, so its
  revision, ignore lists, waits and retries are an issue's; a changed one is read by
  itself in one GraphQL query (`github_issues.pull_detail`): its state, draft flag,
  branches, head and merge commits, merge time, its labels, the first 50 issues it
  closes, its latest 100 reviews, its latest 100 comments and its latest 100 commits,
  then older comment pages as an issue's, until the bodies read, the reviews' included,
  reach the byte bound, and older commit pages until
  `LOOM_KNOWLEDGE_CHANGE_ALIAS_COMMITS_MAX` commits are read, never more pages than that
  many commits fill and none past a page with no commit. Reviews have no older page: a
  query that a server error let answer only at a smaller size has them read again by
  themselves at the size it asked, and the pull request waits unwritten while that read
  fails, so a copy never holds fewer reviews because a request failed. It is composed as
  an issue is
  (`kinds.github_pulls`), with head lines `Pull request: <base> ← <head>` and, once
  merged, `Merged:` and `Merge commit:`; a draft reads `open (draft)`, and its state tag
  is `state:open`, `state:closed` or `state:merged`. Its reviews are turns among its
  comments, by submission time: `Review (<verdict>):` over a review's body, or
  `Review (approved).` and `Review (changes requested).` alone for one with no body. A
  pending review and a commented or dismissed one with no body are left out, and so are
  review comments on lines of code. Its metadata holds `source_change_state`,
  `source_draft`, `source_merged_at`, `source_base_ref`, `source_head_ref` and
  `source_merge_commit`, each only when set, which the kind's default facet rules read
  (`kinds.github.DEFAULT_PROFILE`: `state`, `merged_at`, `base_ref`, `head_ref` and
  `merge_commit`), `source_text_sha256`, its composed text's SHA-256, and the facts its
  links are derived from (`github_pulls.change_facts`): `source_closes`, the addresses of
  the issues it closes, each in its own repository, while it is open or merged (one
  closed unmerged closes nothing), and `source_commits`, its merge commit, its head
  commit and then its other commits newest first, each once as a lower-case full hash,
  at most `LOOM_KNOWLEDGE_CHANGE_ALIAS_COMMITS_MAX`, with `source_commits_omitted`
  counting those that bound and the read left out. A default facet rule whose id or
  field one of the source's own facet rules states, one this build does not read
  included, is left to the source's rule (`source_profile.default_facets`), and the
  defaults are never stored, so the profile a source shows holds its own rules alone.
  The fields of the default facets a source applies are declared as its own rules'
  fields are (`facet_reads.declared_of`), so a search's `facets` and `facet_counts`, a
  document set's facet filters and the `facet_fields` of `knowledge.source.list` take
  them. The sweep never asks for a stored pull
  request, since GitHub neither deletes nor transfers one; its copy is retired by its
  rule or its repository's scope. Each one written adds 1 to
  `loom.knowledge.change_requests_written`.
- **Facts that become links.** An issue's comment query also asks, on its first page,
  its latest 20 duplicate marks and unmarks while its REST `state_reason` is `duplicate`,
  and, in a repository whose pull requests the turn reads, the first 25 pull requests
  that close it; an installation that does not read pull requests is never asked them,
  since GitHub then refuses the whole query. With history fields set, that page also asks
  the first timeline item of their types and the newest 100
  ([issue history](discussion-contract.md#issue-history)). So an issue with no comment
  costs a query when it has one of these to ask, and with history fields set every
  changed issue costs one. GitHub answers an item that these facts, or a pull
  request's closing references, name in a repository the installation may not read as
  null, with a `FORBIDDEN` or `NOT_FOUND` error at its path beside the rest of the
  answer. That item is left out and the rest is read (`github_issues._elsewhere`); an
  error anywhere else, the field itself or its count included, still fails the read.
  The issue's metadata stores `source_duplicate_of`, each item the latest mark or unmark
  of this issue names as kept and marks it (at most 5), and `source_closed_by`, the
  addresses of those pull requests that are open or merged, since GitHub lists one
  closed unmerged too, each only when it has a value (`kinds.github.issue_facts`). Once
  every live replica runs `kinds.github.GITHUB_LINKS_MIGRATION`, a derive of a github
  item applies the kind's default field rules over these keys (`closes`, `closed_by`,
  whose `fixed_by` is stored as the pull request's `fixes` link, and `duplicate_of`),
  their trust entries, the `commit_references` extractor and a container rule reading
  `owner` and `repo` of an issue's or a pull request's address, and runs the kind's own
  derive (`kinds.github.derive_extra`, built for the source's profile before the wave's
  contributors run, with the commit bound read and the backport patterns compiled): a
  pull request a sync wrote aliases each `github://<owner>/<repo>/commit/<hash>` of its
  `source_commits` to itself (`external_key`), so a commit an item names resolves to the
  pull request that holds it (one that several hold, to the one that aliased it last),
  and the source's backport rules link it to the original it carries (`backport_of`,
  asserter `field:backports`). A backport rule this build cannot compile decides
  nothing: no later rule is tried, and the stored `field:backports` link is kept as
  stored, as an extractor's links are when this build does not run it. A read of the
  pull request's own links takes at most 64 of the addresses it is aliased by
  (`store.item_links.ALIASES_READ_MAX`), its own lookup alias among them, in key order,
  so with the commit bound raised past 63 a link toward one of its commits, the merge
  and head commits included, may show on the linking item alone. While the fleet the
  kind's gate reads cannot be read (`source_profile.kind_gate`), a derive of a github
  item writes nothing and its record reads `pending`, since a derive under either answer
  would retract the links and aliases the other asserts. An issue's facts, and so the
  links of its own, are read again only when its listing names it again, once its
  `updated_at` moves, as its closing does; a mark taken back that does not move it
  leaves its link until the issue's next change. A revalidation of an open pull request
  reads its commits past the detail's own page only when its text changed and it is
  written again.
- **Turning pull requests on and off.** The first turn that reads a repository's pull
  requests, after `pulls` is set or the installation gains the permission, lists the
  repository whole from its first issue (`phase: list`), since its listing of changes
  names only those changed after its stamp: `pulls_status` is `backfilling` until that
  listing ends, then `ok`, and `deferred` while a rate limit or the upstream budget cut
  it, which the next turn resumes from its cursor. A repository whose item sets `pulls`
  while the installation does not read pull requests is `missing_permission`: its
  issues are read, its stored pull requests are kept as they are, and the turn does not
  fail. An item that no longer sets `pulls` retires its repository's stored pull requests
  by rule (`rule`), and `pull_documents` reads 0 once they are gone.
- **Node ids.** Each document stores GitHub's node id of its item as
  `source_document_id` (at most 128 characters; none for an entry without one): an
  issue's from its listing's entry, a pull request's from its detail, where it differs
  from the node id of its entry in the issues listing. A transfer keeps the id and
  changes the owner, repository and number, so a copy's `synced_from.document_id` holds
  across it. An issue stored without the id is fetched again whenever a listing names it,
  at its stored revision, and written with it. A repository that holds one is listed
  whole once (`ids_status` `backfilling`, or `deferred` while a rate limit holds it,
  then `ok`), so every such copy gets its id.
- **Turns of an earlier build.** During a rolling upgrade a turn of the previous release
  writes neither pull requests nor node ids, and moves a repository's listing cursors and
  records a change of its ignore lists without the record of them that each turn of this
  build leaves (`cursors_left`). The next turn of this build lists the repository's
  changes again from the stamp it left, so the pull requests that turn passed over are
  written and the issues it wrote get their node ids. It lists the repository whole again
  when that turn took up a change of the ignore lists, which wrote every issue again
  without its node id and left the stored pull requests composed under the old lists, or
  moved a full listing while the repository reads pull requests or runs a backfill, since
  that listing passed over them; a backfill stays `backfilling` until a full listing of
  this build ends. Until every replica runs this build, a full listing that turns of
  both builds share starts again at each turn of this build that finds it moved. The two
  builds also derive a source's copies at different facet digests, since this build's
  hold the kind's default rules: each build that finds the source's derivation idle at
  the other's target starts a catch-up lap over every copy, issues included, and each
  copy the previous build derives again loses the default facets' values, so a pull
  request's `state`, `merged_at`, `base_ref`, `head_ref` and `merge_commit` come and go
  until the roll ends.
- **Open pull requests read again.** The issues listing moves a pull request's
  `updated_at` for an edit of the pull request, but a review may leave it in place. The
  [revalidation pass](#revalidation) at the end of a turn of a source with an item that
  sets `pulls` hands the kind's revalidator (`revalidation_github.GithubChanges`) the
  stored pull requests whose `source_change_state` is `open` among the copies due: each
  is read again by itself, through the installation the turn opened, composed as the
  turn composes it, and written again only when
  its composed text has another `source_text_sha256`, at its stored revision, which the
  listing's own stamp still matches. One GitHub answers missing for is counted `gone`,
  and a complete pass retires it; one of a repository whose item no longer sets `pulls`,
  or every one while the installation does not read pull requests, is `skipped`, and so
  is one whose page fails with a server error, no answer or a body that is not JSON, asked
  once. A rate limit ends the pass `rate_limited`.
- **People.** Each author and commenter is a participant named by login and keyed by
  GitHub's numeric user id as `id:<n>` (`store_kind: github`; the turn map's
  `uid:github:id:<n>` speaker key), a form no login takes, so the key never matches a
  login of digits, which the code plane's change history keys as `github:<login>`. A bot
  or App account is marked non-human. The person preview matches these keys by the user
  id given as an upstream id (`KindSpec.author_id_form`, `github:id:<number>`) or the
  one the organization's SAML single sign-on ties to the person's email (read with the
  App's read access to members), and answers a `github` source `no_author_ids` while
  neither gives one (`directory_unreadable` when the identities could not be read); a person's
  login given as a name also finds their issues and comments by their turns' labels when
  it holds at least three letters, the least a name may hold
  (`person_hash.MIN_NAME_CHARS`); a shorter login finds none. Every write goes through
  `native_write.write_native`, which runs the speaker suppression, so a person erasure's
  keep-out leaves the turns of a person it names out of every later write
  ([speaker erasure](speaker-erasure.md)).
- **The listing.** Each repository is listed by `updated_at`, oldest first, from its
  stamp (`since`, which GitHub reads inclusively). Each later page is a new listing from
  one second before the newest `updated_at` the page before reached, the issues it names
  again passed over: GitHub's `Link` next URL pages by offset, and an issue changed
  between two requests moves to the end of the order, so the link would pass over the
  issue after the page. The link, which must stay on the API host and the listing's
  path, is followed only when a page reached no later change than the one before it, a
  run of changes in one second longer than a page. The turn's document bound and the
  pass's time bound are checked before each page, so a listing of unchanged issues,
  which fetches nothing, stops at them too. After each page whose issues were all
  handled, the stamp moves to that page's newest `updated_at` less
  `source_sync.STAMP_SKEW_S`, never past the listing's start less the same margin and
  never backward, so a turn either bound cuts resumes at the last whole page. Once an
  issue of the listing waits (its comments could not be read, its write failed), the
  stamp stays below that issue's `updated_at` over every later page, so the next listing
  names it again, and the listing does not count as one that reached its end. A wait or
  a held write recorded at a change time the listing passed without naming its issue is
  dropped: the issue was deleted, transferred or can no longer be read, or it changed
  and is named again at its new time. So is one of an issue that is ignored now, and one
  of a repository that is no longer an item. A turn goes through the repositories in
  turn order, starting after the last one the turn before began (`github_next`), so a
  repository whose listing takes several turns does not hold back the ones after it; it
  resumes from its own stamp when the rotation reaches it again. After a turn that read
  every repository, the next starts after the first one a page stuck in (below). An
  unchanged issue costs no request beyond its page.
- **Full listings.** A listing by `since` names only issues changed after the stamp, so
  an issue that did not change, such as one whose write a required suite held and has
  since passed, or one given up before a full sync request, is reached by a full listing
  alone. After its listing of changes, a repository is listed whole when its last full
  listing is older than `LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS`, a full sync
  was asked for after it began, its ignore lists changed, or a held issue of it was
  released. Once due it holds `phase: list` until it reaches its end, so a listing of
  changes that waits on an issue, or a pass that cuts it, leaves it for a later turn; it
  keeps its own cursor (`full_since`, moved as the stamp is) and its start
  (`full_started_at`), which is what it records once it ends, and an unchanged issue
  still costs no fetch. A full sync asked for after that start lists the repository again
  from its first issue, since the pages before were read before the request. Each full
  listing that starts after one completed gives the repository's given-up issues one more
  try (`retry_granted_for`), so a failure that passed is not left in place until the
  issue changes. A listing from no stamp, as a repository's first, is a full one once it
  reaches its end, from its start (`first_listing_at`), however many turns it takes; a
  full sync asked for after that start lists the repository whole after it. A complete
  turn that ends a repository's full listing, once every repository has had one
  (`TurnResult.listed_whole`), ends the source's full listing, as a complete full turn of
  another kind does: it dates `last_full_at`, and `first_full_at` the first time, and an
  `ok` one reads the copies' fields for the card's examples.
- **A page that fails.** A page of issues, of an issue's or a pull request's comments
  (its detail query included) or of the installation's list that GitHub answers with a
  500, 502, 503 or 504, answers with a body that is not JSON (an error page a proxy or
  the host's front end serves under load, with a 200), or does not answer (no
  connection, a cut body, the request's timeout), is asked again at half the size,
  never below `LOOM_KNOWLEDGE_PAGE_SIZE_FLOOR`, after a pause of 1 s that doubles up to
  16 s, `LOOM_KNOWLEDGE_PAGE_RETRIES` times at most (`page_step.fetch_stepping`): with the
  defaults, at 100, 50, 25, 12, 6, 3, then 1. An upstream that times out on a page of
  large entries can still serve a smaller one. No try starts once the pass starts no more
  work (`StepPolicy.until`), so a try's request timeout ends before the pass's deadline
  and the turn records its state; a page cut short there is stuck with the tries it had.
  No other failure is asked again: a rate limit, a refusal or a JSON answer of another
  shape is handled at once, as the other bullets say. The page asked smaller starts where
  the failing one did: a next link that pages by number is rewritten to the page of the
  new size that holds the first entry not yet read, the entries before it on that page
  passed over, and one that pages by cursor keeps its cursor and asks the new size. A
  listing keeps the size that answered for its later pages on that turn. Once a page of
  issues or comments is stuck, the turn asks each later page once
  (`TurnResult.page_stuck`), so an outage costs a turn one step-down and not one for each
  repository and issue. A turn that read every repository starts the next one after the
  first repository a page stuck in, so one whose page stays stuck is read after the others
  and does not take their step-down on every turn.
  - _A page of issues_ still failing after the last retry leaves the listing stuck there.
    The repository is `no_access` with the page's last answer as its reason
    (`http_<status>`, `bad_answer` for a body that is not JSON, or `unreachable`), its
    state's `stuck` records the listing (the cursor it starts from, `stamp` or
    `full_since`), the size, the tries, that reason and when the first turn stuck there
    (`at`, kept while no page of that listing answers), and its container is `no_access`
    with that reason. A turn that could read none of its repositories fails
    `listing_stuck: <owner>/<name> page <n> at size <s> after <t> tries (<reason>)` when
    that one was the first it tried, the page counted from where this turn's listing
    started. The issues of the pages before
    are written, and the stamp stays at the last whole page, so the next turn's listing
    starts with the same page. A stuck listing reaches no end, so it records no full
    listing, starts no sweep and retires nothing of its repository, and the repository's
    `ruled` waits as for any `no_access` one. The stuck state ends at the first page of
    that listing that answers, so a page stuck later records its own time. A turn whose
    listings of the repository fail another way, or that does not read it, ends it too,
    and a turn a rate limit or the pass bound stops before that page answers keeps it.
    List and inspect serve it as the repository's `stuck_since` and `stuck_size` while it
    is `no_access` for the reason `stuck` names, so a record an older build kept past
    another status is not shown; `loom knowledge source inspect` prints the repository as
    `stuck` with the command that syncs the source again, and the source details show it
    as stuck with the size its next page fails at.
  - _A comment page_ still failing makes its issue or pull request wait unwritten with
    reason `comments_stuck`, since a copy with fewer comments would replace the stored
    one; the stamp stays below its change, as for any wait. The comment page after one that
    answered smaller is asked at the full size again, and a page that answered smaller
    does not count against the read's page bound, so a failure never cuts the comments a
    copy holds.
  - _A page of the installation's list_ still failing leaves the list incomplete, which
    is no evidence: each repository it did not name is looked up, and no withdrawal is
    counted. The probe asks each page once, so a check never waits on the retries.
- **Per-repository state.** The sync state's `github_repositories` holds, by
  repository, its id, whether it was private when a turn last found it (`private`), its
  status (`ok`, `no_access`, `rate_limited` or `withdrawn_pending`), reason, the end of
  a rate limit's pause, the start of its last listing that reached its end (`listed_at`,
  which `synced_at` reads for each issue) and of the last such listing that read its pull
  requests with no backfill under way (`pulls_listed_at`, which `synced_at` reads for
  each pull request, so a copy the listing passes over while the installation does not
  read pull requests keeps the time it was last listed), its stamp, its full listing's
  cursor, phase (`list`, then `sweep`) and start (`full_started_at`), the start of its
  last one that reached its end (`full_listed_at`), its sweep's cursor (`swept_after`),
  whether the installation listed it (`in_installation`) and how many complete whole
  lists lacked it since (`withdrawn_listings`), the digest of its ignore lists and its
  source's history fields (`ignore_digest`), the stored issues they leave out that no
  turn retired yet, by number with the revision of each one's copy (`ruled`), where a
  page of its listing is stuck (`stuck`), its stored
  copies and the pull requests among them (`pull_documents`), and how its pull requests'
  and its node ids' backfills stand (`pulls_status`, `ids_status`); keys this build does
  not write are kept. The entry of a repository that is no longer an item stays while a
  copy of it is left, then goes. List and inspect serve it as the sync block's
  `repositories`, with `backfill_stamp`, the full listing's cursor while a backfill is
  `backfilling` or `deferred`. The source's `no_access` holds the names of the
  repositories that are `no_access` (20 at most), which `ops.incidents` names beside the
  source once its turn failed; a source that still reads its other repositories is not
  failing, and reads `behind` once the unreadable one passes its bound. A turn logs one line per repository with its counts and status, and one
  per retirement with its candidates by rule, the copies retired and deferred and what the
  lookups answered, never a title or a body.
- **Retirement.** A stored issue is retired only on evidence of its own, once a turn,
  after every repository was read, through `source_sync.retire_absent`, so a copy under a
  legal hold gets a `deferred` record instead and every removal records how it was
  decided (`mechanism`, never a listing's count or digest). The stored issues the turn
  listed are passed as listed, also on a turn with no candidate, so a deferred one listed
  again at its own address has its record cancelled:
  - _Deleted or transferred_ (`lookup`). A full listing that reaches its end is followed
    by a sweep (`phase: sweep`) of the repository's stored issues the turn's listings did
    not name, in number order from `swept_after`, 100 at a time
    (`github_issues.EXIST_BATCH`) in one GraphQL query whose numbers are typed variables
    (`github_issues.exist`). One GitHub answers missing for (`null` or `NOT_FOUND`) is a
    candidate, which its own REST lookup decides, its redirect never followed
    (`github_issues.lookup`): a 404 or 410 retires it, and so does a redirect to another
    repository's issue (a transfer, told apart from a rename of its own repository by
    GitHub's id in the redirect, never by the name); a redirect to its own repository's id,
    an answer of the issue, a failed lookup and a repository with no recorded id keep it.
    A batch that fails drops the repository's candidates of the turn; the cursor moves
    past an issue only once the turn decided it, so one a stop left undecided is asked
    again.
  - _Ignored_ (`rule`). A listed issue an ignore list leaves out (`ignore_labels`,
    `ignore_issue_authors`) is retired if a copy of it is stored; adding a label changes
    the issue, so the next listing of changes names it. The listing's stamp moves past the
    issue on that turn, so one the turn does not retire, or whose repository is
    `no_access` on it, is kept in the repository's `ruled` with its copy's revision. A later
    turn retires it once a listing of the repository reaches its end without naming it
    again: a label removed since changed the issue, so that listing would name it. An entry
    whose copy no longer has that revision was written again since, by a build that does
    not read `ruled`, and is dropped. A change of the item's lists empties `ruled`, also
    when a turn of such a build took the change up, and lists the repository whole at once
    (`phase: list`), which retires the issues the lists now leave out and writes again
    those they no longer do. An ignored commenter's comments are left out of the issue
    (`ignore_comment_authors`); the issue stays. A stored pull request of an item that no
    longer sets `pulls` is retired by the rule too.
  - _Out of scope_ (`scope_change`). Every copy of a repository no longer an item is
    retired. So is every copy of one that two complete whole lists of the installation, a
    full interval apart, lacked: one the installation listed, or one outside it that
    GitHub answered for before and answers 404 to now. The first complete list that lacks
    it makes it `withdrawn_pending` (reason `withdrawn`), and the turns between whole lists
    do not ask for it; a whole list cut short counts nothing. A repository listed or
    answered again is `ok` with the count reset, and one whose issues were retired is
    listed whole again. Both recur from the repository's state, so a turn that leaves them
    undecided leaves them to the next.
  - _A turn that stops._ The rule's and the scope's candidates are judged before any
    lookup's, so a rate limit or a refused credential a lookup meets leaves them decided;
    a turn that such a stop ended earlier drops its lookups and still retires them, since
    they need no answer from GitHub. Such a turn retires by rule only an issue its own
    listings named ignored, or one of `ruled` once a listing of its repository reached its
    end. A turn the pass bound cuts before its retirements retires nothing, and one it
    cuts during them keeps the retirements judged before the cut: the next one finds the
    candidates left, from the sweep's cursor, `ruled` and the repositories' states.
- **Access.** A turn reads the installation's whole list once a full interval
  (`github_installation_listed_at`), which counts the withdrawn repositories; the turns
  between read it only as far as it names the source's: they stop once it named each of
  them, or once its pages left outnumber the ones not named, each of which costs one
  lookup instead. A repository the list names is read; one it names under another name by
  GitHub's id is `no_access` with reason `renamed: <owner/name>`, its copies kept, until
  the item names the new one. One it does not name is looked up: it is read when GitHub
  answers it to the token, as public or, with the attestation, private. A repository the
  turn cannot read, or whose listing fails, is `no_access` with a reason (`http_<status>`
  for GitHub's answer, `unreachable`, `too_large`, `bad_answer` for an answer that could
  not be read, or `private_unattested`): it keeps its stamp and copies, nothing of it is
  retired, the others are read, and its container fails alone
  ([a source's containers](#a-sources-containers)). The turn fails naming the first such
  repository (`no_access: <owner>/<name>`), which `ops.incidents` lists, only when none
  of the source's repositories reads, withdrawn ones aside: each the turn read is
  `no_access`, and so is each it did not reach, by the status it last recorded. A turn
  the pass bound cut after one unreadable repository fails no source whose others read.
  A later turn that reads it shows it `ok` again, even while one of its issues waits.
- **Boards.** After its repositories, a turn that no rate limit or refused credential
  ended lists the boards its items select and, under `board_rules`, the owners' boards
  for proposals, and links each stored item on a selected board to the board with
  `member_of` (`github_boards.step`, [boards](../features/knowledge.md#boards)). Inside
  the installation are the repositories its list named and each of the source's own not
  `withdrawn_pending`, so a repository whose read failed keeps its items' links. An
  installation without `organization_projects: read` reads no board, and each selected
  board shows `no_permission`.
- **Rate limits.** Each request draws from the upstream budget by class (`rest`,
  `graphql`, `token`) before it is sent. A 403 or 429 that GitHub marks as a rate limit
  (no requests left, `retry-after`, or a message naming the limit, which
  `github.rate_limit_answer` reads for the code plane's client too), or a GraphQL
  `RATE_LIMITED` error, is observed as a 429 with `retry-after`, so the budget pauses,
  and ends the turn `rate_limited`, whichever request met it: the installation's list, a
  lookup of a repository outside it, a page, a comment query, a sweep batch or an issue's
  lookup. The repository being read shows `rate_limited` with the pause's end
  (`reset_at`); no other status is set and no lookup retires anything. A turn during the
  pause is refused at its first draw of the paused class, and after it each repository
  resumes from its stamp, its full listing's cursor or its sweep's.
- **A live read.** `knowledge.get` with `fresh` reads a cited issue's own lookup now
  through the source's installation (`read_item_github.read_github_item`), its redirect
  never followed. The address must name an issue of one of the source's repositories,
  and the sync state must hold GitHub's id of that repository and show it readable as a
  turn reads it, public as its last turn found it (an entry left `private_unattested`
  is not) or private under a statement that covers its id, before any request goes
  out. An address outside them, a repository no
  turn has listed and a private one no statement covers read `no_access` with nothing
  sent: the credential reads nothing past what a turn reads, and the id is what tells a
  transfer (`moved`) from a rename of its own repository (`unknown`). A pull request's
  address of one of the source's repositories reads `unknown` with nothing sent: its turn
  and the revalidation of the open ones read it again. A present issue
  answers its state, `#<number> <title>`, its link and its revision as the turn stamps
  the copy, the digest of the ignore lists and history fields included, so an unchanged
  issue reads unchanged; its text (body and comments composed as a turn composes them,
  the comments read up to 200 KB where a turn reads up to the document's bound) is read
  only when it is asked for, which a fresh read does only for a copy written without a
  revision. A 404 or 410 reads `gone` and a transfer `moved`, which ask the source's sync
  to run; only the sync's own lookup retires a copy. A 403 that is no rate limit reads
  `no_access`. A rate limit answers `fresh_unavailable: rate_limited`; a refused
  credential, an installation that holds more than reads and any other failure answer
  `unavailable`, and the copy is served as stored. A read costs the lookup, and the
  comment query when the text is read; the installation's token is minted at most once
  every 30 minutes for each org and credential in a process, concurrent reads that find
  none joining one mint, and kept only in its memory. A refused credential drops the
  token it refused, so the next read mints the token again and checks the permissions
  again. Nothing is written. A build with no `github` reader answers `no_binding`.
- **Private repositories.** A private repository's audience is its collaborators, which a
  namespace's readers are not, so it is read only on a person's statement that they are
  its intended audience: the person-only kind option `private_repositories_attested`. An
  add whose probe finds a private repository, or an update that adds or changes one the
  stored attestation does not cover, without the option sent in that call, is refused
  `BAD_CONFIG` with reason `private_not_attested`, naming each in `repositories`: an
  attestation covers the repositories it was given for, never a later one. A dry run
  answers each repository's `private` instead. A probe's sample is the issues among the
  five issues and pull requests changed last of the first repository a turn would read,
  public or covered by the attestation stored or given in the call, so neither a dry run
  nor a check shows a title of a private repository no attestation covers. One given on
  update covers every repository the source then holds, all of which are probed for it,
  and that probe is the answer's; another change of the source while it runs makes the
  update answer 503 `OVERLOADED`, to be retried, so a stored attestation never leaves out
  a private repository the source held when it was stored. The source stores when it was
  given, GitHub's ids of the private repositories it covered, and their SHA-256
  (`kinds.github.attestation`, over each one's id and name); the add's or update's audit
  row holds the same hash, and an entry answers the option as `true`. MCP refuses the
  option and names the CLI. A turn reads a private repository only while the stored
  attestation covers its id, so one that turned private, or was made again under its
  name, after the attestation is `no_access` with reason `private_unattested` until a
  person attests again.

The code plane's own GitHub items (`loom.code_gh_items`) are unaffected: the two read
the same API for different planes and share no table.

## Native kinds

Each kind Loom reads itself (`gdrive`, `github`, `linear`, `notion`, `recording`,
`slack`)
declares a spec, `KindSpec` in `server/knowledge/domain/kinds/`, one module per kind,
gathered in `kinds.SPECS`. It is pure data and functions, with no I/O:

- the item types a source is configured with, and the document item types its writes
  stamp (`source_item_type`; '' for a kind's plain documents);
- its options (`OptionSpec`: the key, its default, its parser, whether only a person may
  send it, the migration that admits it and how an entry answers it);
- the document item types `author_tags` covers while it is unset, which is none for
  every kind but `github`, whose issue threads it covers;
- its terms ceiling (`source_contract.Terms`: every copy, or copies for a bounded number
  of days, which `modes.terms_ceiling` reads as a rung);
- its capability words ([source contract](source-contract.md)), each `Y`, `P`, `N` or
  `-`: a word it holds (`Y`, or `P` in part) is one `source_contract.NATIVE_WORDS`
  declares for it (`PARTIAL_WORDS` for `P`), except for `recording`, for which the source
  contract declares only `document_permissions`, the word its participants audience needs,
  left `-` in its spec, while its other words state what its reader does and lift no mode;
- how stale its copies may get (`KindLag`): its freshness target
  (`source_contract.FRESHNESS_TARGET_S`, a reporting target, not the content clock's
  bound; none for `recording`), and the deletion and permission bounds it declares
  (no permission bound where copies are shown to the whole namespace);
- the typed origin locator of a document (`document_id`): `{file_id}`, `{page_id}`,
  `{id}`, `{instance_id, meeting_id}`, `{team, channel, thread_ts | day}` or
  `{owner, repo, number}`;
- when a copy was last confirmed current (`synced_at`): for `slack`, the channel's last
  recent listing for an item that listing reads again, else the channel's last finished
  walk; for `github`, the start of the repository's last listing that reached its end,
  for a pull request the last such listing that read its pull requests with no backfill
  under way; for every other kind, the end of the source's last turn that completed
  without an error (`last_complete_at` in the sync state's detail);
- how its addresses name numbered items (`numbered`), which a
  [tracker binding on Loom's store](../features/tracker/loom-store.md) reads as its items:
  the address root, and whether the container is lower-cased. Only `github` has one: an
  item address ends in the number, under `github://`, with the repository lower-cased;
- the permission paths it offers a source (`permission_paths`, given whether per-item
  paths are on): each path's `access`, whether a person must first acknowledge what the
  source exposes, and the capability word the kind must have proven for it. Only
  `notion` states them ([a page store's permission paths](#a-page-stores-permission-paths)).

**What a write stamps.** `source_sync.write_document` stamps `source_created_at`,
`source_author` and `source_item_type` from what each kind's listing says of the item
(`source_fields.stamped`), each only when known: never the epoch or a time with no
offset, never an author holding an email address, at most 256 characters of a name. A
`gdrive` file's author is its first owner (`owners(displayName)` in the listing), a
`linear` project document's its `creator.displayName`, and a Slack thread's the writer
of its parent message, by display name or an app's own name (none when only a member id
names them). A `notion` page has none: the write reads `created_by.name`, and a page
listing names its creator by id alone; its item type is `meeting_transcript` when it
holds a meeting block and `other_document` otherwise. A channel-day and a meeting
transcript (a Meet export or a recording) have none either. A meeting transcript is
created at the time its listing names, a Meet export's `createdTime`, and at the
meeting's start only when the listing names none, as for a recording. A Slack thread is
created with its parent message, whose time it carries even when retention's cut leaves
the message out.

A meeting or chat item's author is kept only while a turn's speaker or a participant
still names them (`kinds.author_after`): a write checks after the speaker suppression,
and a rewrite that takes a person's turns out of a stored document (a person's erasure,
`speaker_documents.rewrite_document`, or a chat source's retention,
`source_governance`) drops `source_author` and its `author:` tag once its author is
gone (`kinds.author_kept`). When retention cuts a Slack thread's parent, the thread keeps
its starter while they have a later message in it, on a sync's write as on the retention
rewrite.

**`kind_options`.** A shared source of a native kind keeps its options in
`options_json.kind_options`, each as given; an absent key is the kind's default, and a
key this build does not know is read and written back as stored. Only a source that
holds its own credential, is not a worker source and has a spec takes them
(`kinds.takes_options`); `add` refuses them beside the repository check, before the
crawl and connected dispatches, and `update` in `_source_to_update`, before any branch.
An update that sends only `kind_options` is a switch, written under the sources lease on
the row as it is then. The first option, `author_tags`, records whether the source's
documents are to be tagged `author:<name>`: `true` every document item type, `false`
none, unset the kind's default (`kinds.author_types`). Loom stores and answers the
choice, and a copy of a covered item type carries `author:<name>` from its stamped
`source_author`, among the tags its card gives it
([card tags](source-governance.md#card-tags)).

**Drive spreadsheets, text files and comments.** A `gdrive` source's `include` and a
filter's `kinds` also take `sheets`, `xlsx`, `md`, `txt`, `csv` and `html`
(`GDRIVE_MIME_TYPES`; none of them is in the default `include`). A native spreadsheet has
no Markdown export, so `source_sync` asks the store for its `.xlsx` export
(`gdrive.export_xlsx`) under a cap of 10 MiB (`gdrive.SHEETS_EXPORT_MAX_BYTES`, or the
sync's own file bound when lower) and sends the bytes to the extractor as a workbook. The
extractor makes each worksheet a level-1 heading in tab order, so each tab is a section
and the chunker keeps tabs apart. The export is not kept as the original: the store can
make it again. An export the store refuses as too large (`exportSizeLimitExceeded`, a
document's Markdown export included) or one past the cap is given up on at once as
`too_large`, the reason a file over the sync's file bound already had, and the sync state
counts the files given up for size (`sync.too_large`). An uploaded `.xlsx`, Markdown
(typed `text/markdown` only), text, CSV or HTML file is downloaded and extracted as a PDF
is, its bytes kept as the original. The export is sent to the extractor with the `.xlsx`
media type, so a spreadsheet and an uploaded workbook take the same extractor route.

The `gdrive` option `include_comments` (default off) ends each copy with a `# Comments`
section (`convert.comments_section`), a sibling of the file's own top-level sections. The
comments are read with the file (`gdrive.comments`, the fields `gdrive.COMMENT_FIELDS`
name: author display names, times, text, replies; never an email address), deleted ones
left out, oldest first, at most 500 (`gdrive.COMMENTS_MAX`): the read stops paging once it
holds that many, and the section then ends with a line saying more are not shown. The
write happens only when the file's revision changes, and a new comment does not change the
revision, so a copy takes a change of comments or of the option at the file's next write.
A comments read the store refuses or fails is not the file's failure: the file is written
without the section and counted in `sync.comments_unread`, and a rate limit on it stops
the turn as any rate limit does. A Meet export (`meeting_transcript`) reads no comments.

### Where a kind checks a field rule

The exclusion rule kinds `author`, `label`, `container`, `path_prefix` and `min_length`
each compare one field an item carries ([exclusion
rules](source-governance.md#exclusion-rules)). A kind takes the ones its native spec
declares in `KindSpec.admission`, each with where its turn first carries the field, else
the built-in table `source_rules.STAGE`:

| Kind        | `author`  | `container` | `min_length` | `label`, `path_prefix` |
| ----------- | --------- | ----------- | ------------ | ---------------------- |
| `slack`     | listing   | listing     | write        | not taken              |
| `recording` | not taken | not taken   | write        | not taken              |
| `gdrive`    | not taken | not taken   | write        | not taken              |
| `notion`    | not taken | not taken   | write        | not taken              |
| `linear`    | not taken | not taken   | write        | not taken              |
| `github`    | not taken | not taken   | not taken    | not taken              |

A rule checked at the listing keeps an item out before its fetch, as every other rule
does. One checked at write is decided in `source_sync.write_document`, after the fetch
and before the item is written (`Gate.check_fetched`), on what the fetch read
(`source_rules.Fetched`): the text's length in characters and the labels the kind's
`label:<name>` tags name (`kind_tags`). At write, who started an item is what its own
meta says (a chat thread's from its parent message, whether retention's cut kept it or
not), never the written turn map's first turn. A listing never counts such a rule
unchecked. The rules version is read before the check (`source_gate.recheck`), so a
rule removed during the fetch refuses nothing and one saved during it applies. An item
one keeps out is recorded in `kept_out` under the rule's id and is not written, and the
source's stored copy, at any revision, is noted in `rule_stale` for governance to
remove, since no write replaces it: an edited chat thread keeps its revision, so the
copy there can hold the text from before the edit. A later write at the address takes
the note away (`Gate.wrote`), so governance never removes a copy the rules let through.
A chat read that finds a noted copy current, as for a thread edited back to the text
its copy holds, writes it again rather than skip it (`Gate.noted`), so that write's
check keeps or drops the note.
A `recording` or `gdrive` item is also remembered in the kept items at its item time
(`REMEMBERED_AT_WRITE`), and a length rule makes those turns read the kept items, so
the next listing skips it with no describe, download or export while that time is
unchanged. A chat thread's item time, its newest reply's, does not move on an edit, so
a refused thread is read again when a listing names it, as is a wiki page or tracker
issue: at each full listing, and at an incremental one once it changed. An item that
does not say the field is never matched by the rule: the preview counts it unchecked
(`no_author`, `no_labels`, `no_container`, `no_path`, `no_chars`) and it stays.

A write records, only when known, the fields the governance sweep and a rule's preview
judge a stored copy by: `source_container`, `source_labels` (at most 50 labels, `[]`
for an item known to carry none) and `source_path`. A container or label longer than a
rule may name (256 and 100 characters) is left out rather than cut, since a cut one
could match a rule the whole one does not; a path past 1,024 characters is cut to its
deepest folder within the bound, which the path rules that match the whole path match,
and no other. Never the author: an `author` rule reads a stored copy's turn map. A
preview or sweep that holds a `min_length` rule reads each copy's length with its page
(`lengthUTF8(content)`), and only then. A copy written before these keys existed is
unchecked for a `label`, `container` or `path_prefix` rule until its next write.

An item that stands for several, a chat's channel-day, is judged by its parts for the
kinds `participant`, `title_contains`, `author` and `thread` (`source_rules.PART_KINDS`),
and whole for every other kind, by the gate's `RuleSet.match` and the preview's
`_judge_parts` alike.

**The fleet gate.** `source_gates.gate_of` names the highest migration the shapes a
call would write need: the Slack kind, items the id-list config cannot hold, a Drive
file kind an older build cannot list (`GDRIVE_FORMATS`, named in the config's `include`
or a filter's `kinds`, `GDRIVE_FORMATS_MIGRATION`), and each sent option
(`KIND_OPTIONS_MIGRATION`, and the option's own `OptionSpec.gate`).
`source_gates.require_fleet` answers 503 `rollout_incomplete` until every live process
runs it ([rolling upgrades](rolling-upgrades.md), rules 518 and 526). The shared, crawl
and connected `add` and `update` paths all ask it before they write.

## Tracker teams and workspaces

A `linear` source reads either projects' documents (its `project` items, as above) or a
tracker's teams: `team` items, at most 100, or the one `workspace` item, which reads
every team the credential sees. One source never holds both forms, nor a workspace
beside teams. Team and workspace items need a shared source: a connected account reads
projects only. The turn is `source_sync_linear_teams`.

- **Items.** A `team` item names the team's `id`, or its `key` (`ENG`), which the add
  or update resolves to the one team the credential sees under it, refusing
  `SOURCE_UNREACHABLE` for none. Each item's `include` names its data sets: `issues`,
  `projects`, `project_updates`, `documents` and `customer_requests`; without one it
  reads every set but customer requests (`LINEAR_DEFAULT_INCLUDE`). A source's
  data sets are its items' own, so a top-level `include` is refused `BAD_CONFIG` with
  reason `include`, and a team sent again with other data sets replaces the held item.
  `include` on an entry answers the union of the items' sets.
- **Customer requests** carry what a customer asked for, so they are read only on a
  restricted namespace: an add or update that names them elsewhere is refused
  `BAD_CONFIG` with reason `namespace_not_restricted`, and one whose namespace
  classification cannot be read answers 503. A turn reads the classification again
  before it asks the tracker anything: once the namespace is no longer restricted it
  reads no customer request and hands their copies to the privacy removal, even when
  the tracker or the pass's bound ends the turn early, and a turn that cannot read it
  reads none and keeps what it holds.
- **Documents.** Each issue is one `issue_thread` document at
  `linear://<organization>/issue/<id>`, titled `<identifier> <title>`, linked to its
  page, with its comments as turns (`kinds.issues.compose_issue`) and, after them, the
  changes of the fields its source's `issue_event_fields` names as History turns
  ([issue history](discussion-contract.md#issue-history)), each author or actor a
  participant keyed by the tracker's user id (`uid:linear:<id>`, an integration marked
  non-human), which a person preview matches by the id given as `linear:<user id>`. Its
  tags are `team:`, `project:`, `state:`, `label:` and `priority:`. A project, a project
  update and a customer request are plain documents, which name their authors by display
  name alone, at
  `linear://<organization>/project/<id>`, `project-update/<id>` and
  `customer-request/<id>`; a project document lives at its own link, as a project item's
  do. An address names the organization and the node, never the team, so an issue moved
  between the source's teams keeps its copy. Each copy records its team (or data set) in
  `source_container`, by which a turn counts and finds a team's copies, an issue's live
  comment count in `source_comment_count`, and the newest change among its comments,
  archived ones included, in `source_commented_at` ('' for none), which a fresh read
  compares; `list` and `inspect` answer the team entries of the sync state, not these
  keys. Every write goes through
  `native_write.write_native`, so speaker suppression and keep-out apply.
- **Streams.** Issues are read newest change first. A team whose issues were never read
  whole has its own stream from the start; once that stream ends with nothing waiting,
  the team joins the source's shared stream, which reads every such team's changes since
  the oldest stamp among them. Before its issues, a stream reads the comments changed
  since its comment stamp, since a comment's change need not move its issue's time: each
  page of comments has the issues it names read again by id, and an issue's revision is
  the later of the two times. A comment or issue stream stopped by the pass's bound, a
  rate limit or a refused credential keeps the cursor of the page it was reading, and
  its stamp moves only once its last page was handled with nothing waiting, to the
  newest change its first page showed, never past the read's start less
  `source_sync.STAMP_SKEW_S`. An unchanged issue costs no request beyond its page. Each
  other data set has a stream of its own, over the visible teams whose items name it,
  started again from the beginning when that set of teams changes. A full turn reads
  every copy of the source; an incremental one reads the copies of each page it reaches
  and counts the rest by team and data set.
- **Moves.** An issue moved out of the teams the source reads leaves their streams, so
  before them each turn reads the moves stream: the issues changed since its stamp in
  every other team, by id, time and team alone. The copy of one now in a private team
  the key's account sees goes to the privacy removal within the turn; one moved into a
  public team the source does not read is retired at the next full listing. The stream
  shows only issues the key can open, so one moved into a team the key cannot open is
  the next full listing's, whose lookup no longer finds it. A new moves stream starts at
  the turn's time, and the full listing finds what moved before it. On a source whose
  private teams are kept for their members, the moves stream also reads the teams whose
  own stream has not ended, so the copy of an issue moved into such a private team goes
  to the privacy removal as well, and that team's streams write it back; a copy whose
  issue is still in its own team is left to that team's stream.
- **The full listing.** A full turn (`source_sync.full_due`, a full sync request, or any
  turn after a change of the source's history fields until a full listing lists every
  team and data set whole, `history_digest`) lists every id of each team read whole and
  of each data set the turn read, the team listed longest ago first while the pass lasts.
  Each team or data set listed whole is
  settled before the next is listed, and its listing time moves only then, so a listing
  the pass cuts settles what it reached and starts the next turn at the teams it did not.
  `source_sync.retire_absent` retires a copy only when its team's or data set's whole
  listing lacks it and a lookup finds it gone: an issue trashed or in a public team the
  source does not read, an archived issue on a source set to retire them (its removal
  record's mechanism `rule`, else `listing`), a project, project update, document or
  customer request that the teams reading its data set no longer reach, or trashed; any
  other archived item stays, marked archived, and a trashed one is never written. An
  issue the lookup finds in a private
  team goes to the privacy removal, not retired, and so does one the lookup does not
  find: a tracker answers so for an issue moved into a team the key cannot open as for a
  deleted one, which loses nothing by it, and no restorable record is left of what may
  now be private. A data set's lookups read ids and states alone. A listed id with no
  copy, changed after its copy, or an issue whose copy's revision carries another
  history digest (that of the source's `issue_event_fields` once they differ from the
  kind's default) is fetched again, so a changed list of history fields writes each
  stored issue again. A lookup by id reads its answer to the last page before anything
  is decided from it.
- **Trashed and archived issues.** An issue a stream or a fetch by id shows in the trash
  is retired at once, restorably, its removal record's mechanism `lookup` (the full
  listing's lookup records `listing`, as above), and written again at the same address
  if it comes back. The `archived` option chooses what an
  archived issue does: `keep`, the default, keeps its copy marked archived; `retire`
  retires it the same way, mechanism `rule`, from the stream that shows it archived and
  from the full listing, which leaves archived issues out of what it lists. Changing
  the option back to `keep` writes them again as the streams or the next full listing
  reach them. The option applies to issues; the other data sets keep archived items.
- **Deleted comments.** Deleting a comment moves neither its issue's time nor the
  comment stream, so each team whose issues the source reads is reconciled every
  `knowledge_source_linear_comment_reconcile_days` (7): the turn takes the team's stored
  issues in address order, 250 at a time (as many ids as a comment id page holds), each
  slice's copies read only once the turn reaches it, lists the ids of their live comments,
  counts them per issue, and fetches again, whatever their revision, those whose
  `source_comment_count` differs (`linear.comment_counts_differ`), an issue whose every
  comment is gone among them. That costs a request for every 250 stored issues, one more
  for every further 250 comments on them. The teams due go oldest first while the pass
  lasts. A slice whose listing fails, or one of whose differing issues could not be
  fetched or written, leaves the team due from that slice; a rate limit ends the turn,
  and the team stays due from that slice too. A team the pass ends in goes behind the
  other due teams (`reconcile_cut`), so one longer than a pass holds none of them back,
  and its next turn resumes after the last slice it finished (`reconcile_after`). A team
  whose every slice is done records its time (`reconciled_at`), even when the pass ends
  with its last slice. A team never reconciled starts its period at its first turn, whose
  issues are read whole with their comments.
- **A live read.** `knowledge.get` with `fresh` reads a cited issue now through the
  source's credential (`read_item_native.linear_issue_item`), in one request: whether it
  is in the trash or archived, its team, its last change and link, and its newest
  comment's change time. An issue in a team whose issues the source does not read for its
  readers, a private team it withholds included, reads `moved` with nothing else, and the
  turn judges the copy. Its revision is the one a turn would stamp the copy with
  (`kinds.linear.issue_revision`): the copy's own, until the issue's own change is later
  than it or a comment's change is later than the copy's `source_commented_at`, as the
  comment stream would move it, followed by the digest of the source's history fields
  once they differ from the kind's default, so a copy written under another list reads
  changed. A turn reads a comment's time only off its comment stream, so a copy a team's
  first turn stamped with the issue's own change, under a comment changed later, reads
  unchanged; a comment posted since reads changed and asks the
  source's sync. A copy without `source_commented_at`, written before the turn recorded
  it or by a build that does not, compares the issue's own change alone, until its next
  write records it. A deleted comment shows only to the comment reconcile. An issue in
  the trash, or one the tracker does not find, reads `gone`, as does an archived issue on
  a source set to `retire` them; on one set to `keep` it reads `present` with status
  `archived`. A project document reads through its own state, in one request
  (`read_item_native.linear_document_item`) that also names its project's teams: it is
  present while one of them is a team the source reads documents through, as the
  documents stream and the full listing scope them (`kinds.linear.reads_set_team`): a
  team item that names documents, or any team on a workspace item that does, a private
  one only on a source that reads private teams outside the mirror. Otherwise it reads
  `moved`, and the full listing judges the copy; if its project has more teams than that
  request reads, it reads `unknown` when none of those read is such a team. An archived
  document in reach reads `present` with status `archived`, as the turn keeps its copy
  marked archived. A shared source's copy in the mirror reads `no_binding`, since the
  reader reads no access list ([fresh reads](live-broker.md#fresh-reads)). Nothing is
  written. A build with no issue reader answers `no_binding`.
- **Private teams.** By default a team whose visibility is anything but public is
  withheld. The add-only `private_teams` option reads them instead: `access: "members"`
  keeps each private team's copies in the namespace's mirror for the team's members, and
  `access: "namespace"` reads them for every reader of the namespace once the person
  adding the source attests it (`private_teams_attested`, person-only, its statement's
  SHA-256 recorded in the audit row; `--private-teams-attested` on the CLI, the
  dashboard's **Private teams** choice). Members access needs sign-in and
  `knowledge_mirrored_sources_enabled` (`BAD_CONFIG`, reasons `members_need_auth` and
  `mirrored_sources_off`); `knowledge.source.list` answers `linear_private_team_members`
  from the same check, to a caller who may add sources, and the dashboard offers the
  members choice by it. Namespace access without the attestation, or the attestation
  without it, is refused (`private_teams_not_attested`, `private_teams_attested`). An
  update that names either option is refused (`access_fixed`): changing who reads the
  copies takes a new source.
- **Members access.** Every turn of a source in the mirror reads private teams' members,
  every page, up to `knowledge_source_acl_max_entries`: a team past it is
  `members_over_limit` and one whose read fails is `unread`, and either admits nobody to
  its copies; a rate limit or a refused credential ends the turn. That read costs a
  request per 50 members of each private team, 0.5 seconds apart, so the reads go in a
  cycle, as a chat source's do: in team id order from where the last turn's reads stopped
  (`lists_cursor`), until three quarters of what was left of the pass is left
  (`source_sync_mirror.MEMBERS_SHARE_LEFT`). A team the reads did not reach keeps its
  copies' lists, and its issues written that turn admit nobody until the next turn, which
  reads it first. Each issue copy is written at its address with the source's suffix and
  the list its team gives: `anyone` for a public team, the members for a private one. The
  other data sets are read through the public teams alone and admit anyone, so a project
  only a private team reaches stays withheld, and a customer request on an issue of a team
  not known public is left out. The turn reads every copy with sequential consistency,
  once it has asked whether a publication is owed, and after the streams brings each list
  it did not write up to date without embedding again
  (`source_sync_mirror.refresh_lists`). A list widens only on a turn whose moves stream
  and shared issue stream ran to their end, since an issue they did not reach may have
  left the team its copy names, and never on a copy older than its issue or moved out of
  the teams the source reads: such a copy keeps only who both its stored list and its
  team's list admit. A copy whose issue moved into another private team the source reads,
  and which the turn could not write again (its write held for checks, given up, or
  waiting for a retry), still holds the old team's list, so it goes to the privacy removal
  as one moved out of the source's teams does: a held or given-up revision is skipped from
  then on, and a retry may fail for many turns, so the copy goes at once and the write
  that succeeds puts the issue back. A copy the privacy removal leaves for a later turn
  (its holds, deferrals or head unread, or past the turn's 500) admits nobody until it
  goes, whatever its team, so it holds no listing row back. One a legal hold defers stays,
  and its list never widens while the hold lasts, since its issue may have left the team
  the list names; a turn that cannot read the deferrals widens no list. Once every list is
  written, a turn whose moves stream and shared issue stream ran to their end writes the
  source's listing row itself, as a chat source's turn does, so the listing stays current
  between full turns: with its own start once it read every team's members, or with the
  start of the turn that began the cycle it ended (the cycle's `lists_since`). When the
  pass cuts those streams, or one of their pages fails, the member reads still move the
  cycle on, but the start they vouch for waits in the state (`lists_pending`) and the next
  turn whose streams end writes it: a copy the streams did not reach may hold the list of
  a team its issue left, and a row is never newer than the lists it vouches for. A team's
  own stream does not hold the row back, since the moves stream reads its team meanwhile,
  so a team added with many issues, or a new source's first streams, leave no copy of the
  source unread while they span several passes. A full listing or comment reconcile runs
  after the streams and changes no list, so one the pass cuts, or a page of either that
  fails, does not hold the row back either: a team whose reconcile spans several passes
  leaves no copy of the source unread. A list left unwritten fails the turn, and a
  publication owed when the copies were read, or when the turn ends, keeps the cycle and
  the listing where they were. A full listing alone vouches for no list.
- **Withheld private teams.** A withheld team's issues are never read, and the copies it
  held while it was public go to the privacy removal (cause `channel_change`), 500 a
  turn from a page of 1,000 addresses, unheld ones first, a held one deferred until the
  release leg removes it (`tracker_release`).
  A page whose every copy is deferred moves the next turn to the next page, and the one
  past the last starts over at the first, so copies a hold keeps cost one page a turn. A
  team known private stays so for its copies until none is left, though the key's
  account loses sight of it or an admin removes its item. The turn it turns private,
  each copy of the other data sets its item names is looked up by id within the public
  teams that still read the set, and one none of them reaches goes to the privacy
  removal the same way, so a project only the team reached leaves search with its
  issues, not at the next full listing; that turn reads every copy of those data sets
  once, and asks the tracker for their ids and states alone. Customer requests are
  looked up only on a turn that reads them: one that cannot read the classification
  leaves them to a later turn. A team the credential no longer lists has one of its
  issues asked for each turn: a tracker lists only the teams whose issues the key's
  account can open, so a team that turned private to accounts the key's is not among
  drops out of the listing, as a deleted one does. When the key sees none of its issues
  it is taken as private, failing closed, and its copies go to the privacy removal. One
  whose issues the key still sees is `not_visible`: at a full listing each of its copies
  is looked up, and one found gone is retired as above. A team or data set the source no
  longer reads has its copies retired with a restorable removal record, a page of 1,000
  addresses a turn, which moves on as above, unless a hold covers them.
- **Per-team state.** The sync state's `linear_teams` (a source in the mirror's own row
  there) holds each team's key, name, status (`ok`, `archived`, `private_withheld` or
  `not_visible`), whether it is private, its withheld issue count, its copies, its
  last comment reconcile and where one under way resumes, and, for a private team read
  for its members, how its members were read (`acl_state`); `linear_streams`,
  `linear_sets` and `linear_moves` hold the
  streams' stamps and cursors, and `linear_removals` the page each removal reads next.
  `list` and `inspect` answer `teams` (at most 500, in name order) and `teams_total`,
  each team and its item judged as a channel is ([a private container in
  listings](#a-private-container-in-listings)). A source with a shared connection
  answers each team's `documents`, its turn's count over every issue, only to a caller
  whose labels may hide no document of the namespace. A turn logs counts only.
- **The probe.** An add or check refuses a team the credential does not see, samples
  one page of issues over the public teams, and answers how many private teams it
  withholds.
- **The credential.** A read-only API key, sent as it is, or an app's client credentials:
  a JSON object of exactly `client_id` and `client_secret`, each 1 to 256 printable ASCII
  characters with no space, the id with no colon (`linear.client_credentials`). For
  those, every request the client sends for a source (its turns, probes, push setup and
  live reads) carries `Bearer` and a token minted with the client-credentials grant and
  the `read` scope (`linear.app_token`); a token granted anything but `read` alone is
  refused, at every mint. The token endpoint draws nothing from the upstream budget and
  follows no redirect. The token lives in the process's memory alone (the
  `linear.app_tokens` cache), keyed by the org of the request's draw scope and a SHA-256
  of the credentials, so two orgs never share one and a rotated secret mints anew. It is
  kept until a day before it expires, or for half its life when that is under two days,
  and for an hour when the answer states none. Concurrent first requests join one mint,
  and a token the tracker refuses is dropped, so the next request mints again. A JSON
  credential that is no app's is refused before any request, and the operator's feed,
  which draws in no scope, mints nothing. The token never reaches the sync state, a log
  record or an error text; the sealed credential is the client id and secret.
- **Push.** The tracker's issue and comment deliveries, which a project source ignores,
  request a sync of a source of teams.
- **The fleet gate.** Team and workspace items, and an item with `include`, need
  migration 346 on every live process (`LINEAR_ISSUES_MIGRATION`, [rolling
  upgrades](rolling-upgrades.md), rule 659). An add or rotation that sends app client
  credentials needs migration 348 (`LINEAR_APP_CREDENTIAL_MIGRATION`, rule 661), read by
  `source_gates.credential_gate`, since `gate_of` takes no credential and an update sends
  none.

## A page store's workspace

A `notion` source reads either listed pages and databases (its `page` and `database`
items) or the one `workspace` item, which reads every page and data-source row shared with
its integration, with `exclude_data_source` and `exclude_creator` items beside it (at most
100). One source never holds both forms, and only a shared source holds a workspace: a
connected account reads its own pages. The turn is `source_sync_notion_workspace`, which
writes each page as the page turn does (`source_sync_notion.read_page`, `write_page`).

- **The listing is a union.** The store's search does not promise every page, so no single
  read is a complete listing. A generation lists the union of the search's pages and data
  sources, a traversal of every known page (its child pages and the child databases in its
  blocks) and each data source's rows, queried in windows of creation time a result page
  at a time. A query the store answers incomplete is split at the middle of what is left
  of the window until it answers whole (`partitioned_queries`); one still incomplete at a
  second marks the generation incomplete. A query that fails is sent again by a later
  turn, three times in all, and one that failed them all marks the generation incomplete
  too. A search answer marked incomplete in the generation's listing is counted
  (`search_incomplete`), since the traversal and the queries list what it left out.
- **A generation spans turns.** The sync state keeps the traversal as ids, counts and
  times, never titles (`kinds.notion`): `traversal` (the generation, its phase and search
  cursor, its counters and the request it started for), `changes` (the reading of the
  edits since the stamp), `child_pages` (each page's holder and the generation's mark of
  what it did with the page), `data_sources` (each data source's holder and the
  generation that last queried it), `queue` (the pages, databases, data sources and
  windows left, at most 5,000 pages; a page found past that waits in its mark) and
  `checkpoint_at`. After the edits since the stamp (below), a turn goes on with the id
  pass when one is due (below), then with the generation until the pass's budget is
  spent, and one the budget stops is marked cut, so it records no complete turn. It
  handles each page once a generation and writes its mark after the outcome, so a page a
  turn stops at is handled again and no unchanged page's blocks are read twice. Each page
  is looked up once a generation (a query's row arrives whole); one whose stored copy has
  its revision has no block read, unless the page turn reads that copy again
  (`source_sync_notion.refetch_unchanged`), and what it held when last read joins the
  queue instead. A page whose read or write fails on what may pass is marked to be handled
  again by the next turn, in any phase: until its wait gives up when its blocks or write
  fail, until it reads, is refused or is gone when its lookup fails; its stored copy
  counts as listed. A generation starts when the last one is done and the full interval
  has passed, or for a full sync request, once a request; a new one carries the old
  queue's work. A retry request gives the pages it re-queues one more try in the current
  generation. An update that replaces the workspace item with pages or databases drops
  the traversal's state, `child_pages` included, and so does the record of a workspace
  turn that ran meanwhile: the page turn would read every page the traversal knew as a
  child of its own pages.
- **The edits since the stamp come before the generation.** Each turn, once it handled
  again the pages a failure put off (above), reads the search's pages edited after its
  stamp, newest first; a data-source row is a page, so the search lists an edited row and
  no data source is queried for it. A listed page whose stored copy has the listed edit,
  read past the settle margin, and a turn map costs no read, and a row the search shows in
  an excluded data source costs none at all. The reading is a round that keeps its search
  cursor in `changes`, so a turn the pass's budget cuts leaves the rest to the next; once
  the round ends, the newest edit its first page listed is the stamp, unless a search page
  of the round answered incomplete: the stamp then stays, the turn is marked
  (`listing: incomplete search`), and the next round lists the same edits again. That
  stamp is the reading's own: the source's stamp moves only on a turn that ended whole, so
  a page that failed elsewhere in a turn would hold it, and each round would list a longer
  window.
- **Exclusions and fail-closed ancestry.** A page is kept out when it is a row of an
  excluded data source, an excluded person or integration created it, or a page or data
  source above it is kept out. An excluded id that names a database, stored past the 20
  an add or update checks, keeps out the database's data sources and rows. A row the
  search shows in an excluded data source is kept out unread; any other page is read
  before its exclusion is judged, since a search may answer partial objects. Its place
  is walked up its parents: a parent this generation handled or kept out answers at once,
  and at most 32 others are looked up. A walk that tells keeps its verdict for the turn
  for every parent it passed; one that cannot tell keeps none, so a later walk, nearer
  the top or past a lookup that failed once, may tell. A refused or failed lookup, or the
  bound, cannot tell: the page is not written, its stored copy is kept, and it is counted
  (`ancestry_unknown`) until the generation reaches it again from a parent it read.
- **Retirement evidence.** Once the queue is empty, each stored page the generation did
  not list is looked up by itself: one the store answers 404 for or has in the trash is
  retired (`listing`, with the generation's count and digest), one an exclusion keeps
  out is retired as decided by a rule (`rule`), and any other is kept and marked, so the
  next generation reads it from where it sits. A refused, failed or rate-limited lookup
  retires nothing; a rate limit leaves the phase `retiring` for the next turn. A
  generation that went incomplete retires nothing. `full_listed_at` is written only when
  a generation completes and was not incomplete, so an incomplete one leaves the next
  generation due as soon as the last complete one makes it; a workspace turn is never a
  full turn.
- **The id pass.** Every source that holds its own token, with a workspace item or with
  page and database items, also runs an id pass (`source_sync_notion_unshare`), due half
  its unshare bound after the last one started. A workspace turn runs it after the edits
  are read and before the generation; a page turn, after its listing and before a full
  listing's retirement. It keeps its state under the sync state's `unshare` key (step,
  search cursor, the pages left to look up, those whose lookup failed with the time the
  bound counts from for each, counts and times) and, while its listing spans
  turns, the stored pages the search listed in the `unshare_seen` map. It lists the
  search's page ids, then looks up each stored page the search did not return: only a
  lookup that answers not found, in the trash or archived retires, recorded as decided by
  `lookup`. Absence from the search retires nothing, a page stored at more than one
  address is decided once each of its copies is, and a page whose retirement waits on a
  legal hold is not looked up again. A page whose lookup failed is asked again after the
  pages not yet asked. A page it retires from a workspace source
  leaves `child_pages`, so the next generation does not read it. A rate limit or
  the end of the pass's time stops the pass alone, and the turn keeps what its own
  reading completed
  ([a page store's unshare bound](../features/knowledge.md#a-page-stores-unshare-bound)).
- **The fleet gate.** Workspace and exclusion items need migration 378 on every live
  process (`NOTION_WORKSPACE_MIGRATION`, [rolling upgrades](rolling-upgrades.md), rule
  744).

### A page's copy

Both turns compose a read page's copy the same way (`kinds.notion.page_document`) and
write it through `native_write.write_native`, which runs the namespace's speaker
suppression first:

- **Text.** The page's rich-text properties lead it, one `<Property>: <text>` line each,
  then its blocks' Markdown (`convert.page_markdown_spans`), where a meeting block writes
  its summary, notes and transcript, each under a heading of its own. The client reads
  the three sections through the ids the meeting block points to (`notion.page_blocks`,
  within the page's request bound).
- **Tags.** The first status property with a value, else the first select with one,
  gives `state:<value>`; each select value and multi-select option gives
  `prop-<slug>:<value>` (`kinds.notion.page_facets`). They reach the write as the kind's
  own tags (`kind_tags`), outside the managed prefixes, so a catalog restamp keeps them.
  The type of a property decides, never its name. At most 20 tags and 20 leading lines
  are kept, and what is dropped is counted in the copy's `dropped` metadata by reason
  (`tags_over_limit`, `lead_over_limit`, `value_empty`).
- **Turn map.** Every page has one (`kinds.notion.page_turn_map`): a turn per run of
  consecutive blocks one user created, each block's turn its own characters and never its
  children's (`convert.BlockSpan`), so cutting one author's turns leaves every other
  block whole. The participants are the page creator and each block's creator and last
  editor by user id (`store_kind` `notion`, keyed `uid:notion:<id>`); a last editor of
  another's block is marked `edits_unattributed`. A page holding a meeting block is a
  `meeting` discussion, the summary one `agent` turn and each labelled transcript
  paragraph a turn of its speaker; any other page is `other_document`, read by the
  speaker reads (`discussion.turn_mapped_doc`) but naming no speaker in a hit. No user
  id is written to the document's metadata.
- **Counts.** A copy's `skipped_blocks` holds the blocks it left out by type, a meeting
  section its block does not point to or the store cannot find among them
  (`meeting_notes.<section>`); its `dropped` holds what its properties lost and a
  transcript that names no speaker (`transcript_unlabelled`). The turn's sync state holds
  the sum of the `skipped_blocks` of the pages it wrote, replaced each turn, which the
  source's `sync.skipped_blocks` answers (`KnowledgeSourceSync`) and the source's details
  in the dashboard list.
- **The re-read of a copy with no map.** No backfill can map a page, since its blocks'
  creators are not in its text. Each turn reads which of its stored copies' revisions
  have a map (`source_sync_notion.stored_pages`, `discussion_turns.mapped_among`), and a
  copy with none, stored before its map was kept or whose map's write failed after its
  row, is read again at its unchanged revision at its next listing, until it has one
  ([rolling upgrades](rolling-upgrades.md), rule 748). A turn that cannot read the maps
  marks none, and the next one reads them again.

### A page store's permission paths

The store reports no page's sharing to an integration, so a shared `notion` source is
never offered per-item (`mirrored`) access (`kinds.notion.permission_paths`). It is
offered collection-wide (`namespace`) access once a person acknowledges what it exposes,
and `observed` access, read through the accounts people connect themselves, once the
kind's committed live verdict proves `person_listing`
(`native_proof.NATIVE_PERSON_LISTING`, never `NATIVE_PROVEN`) and per-item paths are on.
A person's own source is read by its owner alone and is offered no path.

- **What a source exposes** (`notion_paths.exposure`, `kinds.Exposure`). A workspace
  source's roots are the pages and data sources at the workspace's top that its sync
  state knows (`child_pages`, `data_sources`), each with the pages under it at any depth.
  A page found gone or unread counts nowhere, and so does a page an exclusion keeps out
  and what sits under it; a page whose chain of holders leaves what was read, or loops,
  counts under no root (`other`). The exposure is complete while the latest generation
  has ended with nothing left out: once another starts, it is incomplete until that one
  ends. A page root is titled as its stored copy where the caller's label scope admits
  that copy, and stays untitled otherwise (`sources.copy_titles`). A data source
  or database root is titled as the store answers it, one request each for the first 20
  (`EXPOSURE_TITLE_READS`); one the store answers not found or refused, which the state
  holds until the sync next opens it, stays untitled. A source that names its pages and
  databases exposes those, uncounted. At most 200 roots are named, the largest first,
  and the rest counted (`kinds.EXPOSURE_ROOTS_MAX`). What an acknowledgement confirms is
  a digest of every root's id, named or not, and the narrower flags
  (`Exposure.hash_parts`): the page counts, and so which roots are named, are shown, not
  confirmed, so a page added between the two does not refuse it. A reading that stopped
  short confirms only that it did, not its roots: which roots a bounded reading reaches
  moves with each page added or edited.
- **A source being added** (`notion_paths.preview`) is read from the search before
  anything is stored: its data sources, then its pages, at most 20 result pages in all
  (`EXPOSURE_PREVIEW_PAGES`), with the source's exclusions judged on what the search
  answers. A partial object carries no creator, and the preview reads no page for one,
  so a creator exclusion keeps out only what the search answers whole and the counts may
  hold pages it keeps out; an excluded data source keeps out its rows either way. A page
  whose parents the preview did not reach counts under no root. The preview is complete
  only when both searches ended inside the bound and no result page said the store left
  results out; it reads on past such a page, so its counts hold what the bound let in. A
  source that names its pages and databases previews those, uncounted, each titled as
  the store answers it, one request each for the first 20.
- **A person's own listing** (`notion_paths.list_for`) is every page the search lists to
  that person's account, at the address the sync writes and with its last edit; a page
  the search answers without its link is read for it, and a page in the trash or
  archived is left out. A result page that says the store left results out fails the
  listing, as a failed request does. The search lists the latest edit first, so a page
  edited while the listing reads moves ahead of where it stands: once the search ends,
  the listing reads it again from its head back to its own start, less the settle
  margin, and lists a page it met twice once. A listing that ends holds every page the
  person opened throughout, but one edited again while that last round reads, which the
  next listing holds. `lookup` answers whether the account opens a page now, a page the
  store answers not found or refused, or in the trash or archived, being one the person
  cannot open. `fetch` composes a page the account opens as the sync composes its copy
  (`kinds.notion.page_document`) without writing it. It raises not found for a page
  `lookup` answers no for; for a page the sync writes no copy of
  (`source_sync_notion.unwritten`) it raises `NoText` when the page holds no text and
  `TooLarge` past the size bound. Whether only one person may open a listed page cannot
  be told (`private_to_one` answers unknown). Every request draws on the caller's
  upstream budget scope.

## Surfaces

- **Ops.** `knowledge.source.add` takes `items` or `links`, `credential_mode` and, for
  `crawl`, `directory_subject` and `subjects`; `update`, `parse_links`,
  `connection.list` and `connection.disconnect` are new (a connection starts in the
  dashboard, `POST /v1/connect/<kind>/start`); `list` and `inspect` show items, modes
  and, through the check, the documents each owns. A mirrored source shows its document
  counts to nobody, apart from what a checked leg lists to an admitted reader. A
  connected source's items and sync state go only to its verified owner; a namespace
  admin sees neither but can still check, sync and remove it, and reads who connected it:
  `list` and `inspect` answer a connected source's `owner_subject` to its owner and, on a
  deployment that requires sign-in, to an administrator of its namespace. The name is a
  column of the registry row, derived from no document, and is served on a marked request,
  so the request's stored arguments stay masked. Any other viewer sees a mirrored
  source's kind and, for a connected one, its owner as "a connected account", not its
  items, `config` or `created_by`; its error text
  carries codes only, for every viewer. `list`, `inspect` and `add` answer `access_rule`,
  the codes for who reads the source's copies. `inspect` answers the listing state in
  `permission_evidence` (exception 3): a connected source's to its owner, and that of a
  shared or crawl source whose rule is `source_permission_checked` to an administrator
  of its namespace. It is read from the plan the request already prepared, after the
  titles; every other source and caller gets `""`, which confirms nothing, and `list`
  answers no state. `knowledge.source.worker_assign` assigns
  a source to a worker subject and `knowledge.source.worker_assign_preview` says what
  that assignment would do, writing nothing
  ([assigned sources](#a-source-a-worker-syncs-for-an-agent)), and `list` and `inspect`
  answer its `uri_prefix`, the start of its copies' addresses
  ([a worker subject's turn](#a-worker-subjects-turn)), and in its `sync` block
  `copies_withheld_at`, `copies_delete_at` and `copies_withheld`; `list` answers
  `copy_counts.withheld_sources`
  ([copies of a connection nobody verified](#copies-of-a-connection-nobody-verified)).
  `knowledge.source.import_archive` records a chat source's archive import as a dry run
  job, confirms its preview, cancels one or undoes one, for a namespace admin over HTTP, an
  SDK or the server CLI's `loom knowledge source import-archive`, and `inspect` lists the
  source's jobs to its admins ([archive import](#archive-import)), which
  `loom knowledge source inspect` prints.
  Python and TypeScript SDKs are regenerated.
- **CLI.** `loom knowledge source add|update|list --namespace <ns> --link <url>...`
  (`--credential-file`, `--connected`), `loom knowledge source assign` (`--dry-run`
  previews it), `loom connect gdrive|notion|linear`,
  `loom connection list|disconnect`, `loom knowledge mirror erase --all` ([restores and
  rollback](#rolling-upgrades)), and `loom call knowledge.source.inspect`, which answers
  a connected source's owner its listing state as a code.
- **Dashboard.** The Documents page's Sources section: paste many links, a preview of what each
  resolves to and which could not be read, Check, Add, edit items, who reads a source's
  copies in the words of its `access_rule` (Add waits for a check that states one), and
  each source's last sync (a mirrored source's status code only). Its add dialog picks
  the destination among the place in view and the collections the person writes, says
  who can see the pick from `grants.list` on it and on each collection above it, sends
  every call to the pick, and reads that audience again before Add, adding nothing when
  it changed or could not be read. On a person's **My files**, which hold no source, Add
  a source opens the dialog with no pick, after one `knowledge.source.list` on that place for whether
  the deployment adds sources. The dialog's New collection sends `collection.create` and
  picks what it answers; the first `grants.list` and `knowledge.source.list` on that
  collection are read again while they are refused or name no grant. It calls
  `collection.list`, `collection.create`, `grants.list`, `knowledge.source.list` and
  `knowledge.source.add` only, and each is authorized on the place it names. Settings → Connected
  accounts: connect, see, disconnect. The repository card keeps its own sources. A
  connected source's details word its listing state in a Permissions row, to its owner
  alone; any other reader is told the owner sees it. An administrator of the place
  reads who connected such a source on its card and in its details, and the Permissions
  row of a source no person owns. An assigned source whose copies are
  withheld says so on its row, with how many, since when and when they are deleted; the
  Documents page's Sources button carries a warning mark while a source of the place is
  withheld, and `?sources=open` opens the section. The subject that assigned a source
  edits its items and its document limit from the row's Edit assignment, which saves
  only an assignment the preview answered.
- **Agents.** Every op reaches an agent through `loom_op`. The mentor reference gains a
  line: handed a store link and asked to bring it in, call `knowledge.source.update`
  with `links` on the caller's connected source for that store, or `add` one; with no
  connection, `connection.list` answers the dashboard link
  `<public base>/settings/connected-accounts?kind=<kind>` to hand back.

## State notices

A namespace webhook that names `source.state_changed` is told when a source shown to
every reader of its namespace enters a failing sync state or leaves one
([change webhooks](../features/memory/writing.md#change-webhooks)). A mirrored source
sends none: a namespace's webhook must not learn of a source its readers do not all see.
Of the rest, only a shared or worker source sends, the modes whose status
`knowledge.source.list` shows every administrator of the namespace: a connected source's
status is its owner's and a crawl source's a current operator's, and a mode a later build
writes sends nothing from this one (`source_state_notices.record`).

- **States.** A source's notice state is its shown status (`sources.shown_status`, so a
  governance block reads `blocked`) when that status is in `sync_health.FAILING`, and `ok`
  when the source synced or its failure was cleared: never run or cleared, ok, importing,
  provider removed. `credential_revoked`, a token refused as revoked for a day, reads
  `credential_invalid`, the refusal it goes on from, so the day sends nothing whatever the
  sync health sets hold. A move between two failing statuses is a transition too. A turn
  that a rate limit or an unanswered budget store stopped (`rate_limited` or
  `upstream_budget_unavailable`, and a worker source's `failed` turn with reason
  `rate_limited`) reads `ok` when it listed or wrote a document first (`documents_seen` or
  `changed`; for a worker source, `counts.listed` or `counts.uploaded` of the turn's last
  commit, the one that writes its status): the upstream answered it. One that listed and
  wrote nothing has no notice state, nor has a worker commit partway through the turn
  after it, whose counts are of that later turn. It sends nothing and leaves the record
  as it is, so a failing source whose first call meets a rate limit between two failures
  sends no recovery. A turn held because its upstream did not answer its fetches
  (`dependency_hold` with an `upstream` hold, `sources.dependency_hold_of`) does the same
  until it wrote a document (`changed`), so a listing that answers while every fetch fails
  is no recovery. A hold of another dependency (the embedder, the database, an extractor
  service) reads `ok`, as sync health reads it. A status outside `sync_health.KNOWN`, which
  a newer build wrote during a rolling upgrade, sends nothing and leaves the record too,
  so an older replica never reads a newer failing status as a recovery.
- **Where sync health reads differently.** The notice reads only the status a write
  records, while the Library row, the catalogue card, Health → Sources and a read's
  coverage also read the time since the last sync:
  - A worker source's rate-limited turn ends `failed`, which those surfaces read as not
    syncing for a worker source (`source_worker_schedule.source_freshness`), while its
    notice treats it as a native `rate_limited` turn. A worker source whose every turn
    meets a rate limit on its first call reads not syncing there and sends no failure
    notice.
  - A worker source whose worker stops committing reads not syncing once a day passes
    with no verified turn (`source_worker_schedule.SILENT_SECONDS`). No write rewrites
    its status, so no notice is sent; the worker's next commit is compared with the
    record as any write is.
  - A native source whose turns a rate limit, an unanswered budget store or its
    upstream's hold stop before they write keeps the notice state it had, while those
    surfaces read it paused while its budget's pause runs and otherwise by the age of its
    last sync: a source the notice reads as failing can read current there.
- **Where.** The writes that end a turn or edit a status record the notice in the detail
  they write (`source_state_notices.DueNotice.recorded`): a native turn's `_write_state`, a
  worker source's commit and `edit_sync_detail`, through which a scheduled probe records
  its outcome and a passing probe or check releases a source whose upstream API was turned
  off. The record is made inside the sources lease, against the detail read under it, and
  the event is announced once the write returned and the lease is released
  (`source_state_notices.sent_on_exit`): a write that fails sends nothing, and two writers
  never both send one move. Once the write returned, the event
  is announced whatever ends the call after it (a lease release, a later step, a
  cancelled request, whose send runs to its end through `shielded.finish_cleanup`), since
  the stored record holds the move back from every later write. A status another write
  sets, such as a governance pass's block, is sent by the next of these writes.
- **At most once.** The record is written before the event is announced, so an
  announcement whose outbox insert fails, or a write that landed although its call
  raised, loses that event; the source's next move sends the next one.
- **The record.** The detail keeps `notified: {state, at, sent}`, the state the last
  notice was sent for, written in the same version as the status it describes. Each
  write compares its notice state with `notified.state` (`ok` when there is none), not
  with the previous status, so a move that one write held back is sent by the next. An
  older build writes the key back as it read it and sends nothing, so a status it writes
  during a rolling upgrade is sent by this build's next write (rule 22 of
  [rolling upgrades](rolling-upgrades.md)).
- **The window.** `sent` maps each transition (`ok>failed`) to when it was last sent. A
  transition sent within `source_probe_interval_seconds` is not sent again and leaves the
  record as it was, so a flapping source sends at most one notice of each direction per
  interval, and the first write after it catches up. A worker source's commit into a
  status that starts no turn until a person acts (`source_worker_schedule.needs_person`:
  `needs_reconnect`, `blocked` or `upstream_disabled` with no request waiting, or
  `revoked`) is sent within the interval too: no write follows it to catch up, and only
  the person's act ends it, so it cannot flap. Entries older than the interval are
  dropped at every write of a status that has a notice state.
- **The event.** Its id is the first 32 hex characters of the SHA-256 of the webhook id,
  the event type, the source id, both states and the transition's time: a write path that
  announces the same transition again keeps the id, and each webhook has its own. The
  outbox row carries `source_id`, `source_state` and `previous_state` and no memory key,
  so the delivery worker reads no memory history for it. The body names the source by its
  id, which `knowledge.source.list` answers, and carries no name, error or upstream text.
  A namespace erasure deletes the rows with the namespace's other outbox rows.

## Data model

ClickHouse, additive migrations:

| Table                              | Key                                                           | Holds                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ---------------------------------- | ------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loom.knowledge_sources` (columns) | `(org, namespace, name)`                                      | `source_kind`, `credential_mode` (default `shared`), `access` (default `namespace`), `owner_subject`, `items_json`, `options_json` (a crawl's `directory_subject` and `subjects`; `mine_decisions: false` on a shared source whose mining is off, and `mining_enabled_at` on one an admin turned mining on for while it was rolling; a shared native source's `kind_options`, a Drive source's `rolling_days` and `rolling_rederive` among them), `secret_enc` |
| `loom.knowledge_mirrors`           | `(org, namespace, mirror)`                                    | `deleted` (written once a namespace erasure or the mirror-erase command has erased the mirror); at most one live mirror per namespace                                                                                                                                                                                                                                                                                                                          |
| `loom.knowledge_mirror_latch`      | one row                                                       | `set_at`: the deployment once had the switch on; the mirror-erase command deletes it last. It holds no memory content. Under the Postgres authority it is a Postgres row, which also holds the boot copy's `keeper_copied_at`, and the erase clears `set_at` and keeps the row ([the latch under the Postgres authority](#the-latch-under-the-postgres-authority)).                                                                                            |
| `loom.documents` (column)          | as today; in a mirror `source_uri` is `<address>#<source id>` | `access_json`: a mirrored document's permission list (`emails`, `owner`, `groups`, `domains`, `anyone`, `unread`); empty elsewhere; under the Postgres authority it rides in the head's `row` jsonb, no migration                                                                                                                                                                                                                                              |
| `loom.knowledge_source_listings`   | `(org, namespace, source_id)`                                 | `name`, `started_at` (the start of the source's last complete listing), `version`; `namespace` is the mirror                                                                                                                                                                                                                                                                                                                                                   |
| `loom.knowledge_group_members`     | `(org, namespace, source_id, group)`                          | `name`, `members`, `read_at`, `deleted`, `version`; `namespace` is the mirror                                                                                                                                                                                                                                                                                                                                                                                  |
| `loom.connected_accounts`          | `(org, subject, kind)`                                        | `connection_id`, `account_id`, `workspace_id`, `account_email_enc`, `scopes`, `credential_enc`, `active`, `refresh_id`, `connected_at`, `disconnected_at`, `version`                                                                                                                                                                                                                                                                                           |

This is an authentication control registry, keyed by canonical sign-in owner across
namespaces, like the sign-in and revocation registries. It is not a memory-content row:
`namespace`, `agent`, end-user `user_id` and `session_id` would falsely bind one provider
connection to one requesting session or namespace. Source registrations retain their
namespace and worker provenance; account changes use the authenticated actor in audit.
The explicit owner erasure axis covers sealed identity and credential history rather
than guessing a memory `user_id` from the sign-in subject. Auth invokes a required lifecycle
port; the HTTP and CLI composition roots bind its knowledge implementation before
accepting mutations. An unbound process refuses retirement rather than skipping it.

The account registry seals its optional display email in `account_email_enc`. Its
`workspace_id` distinguishes provider workspaces, `connection_id` fences replacement
and disconnection, and `refresh_id` reserves one rotating refresh. Source rows retain
that exact connection id with their canonical `owner_subject`; `created_by` remains
audit attribution and supplies no credential authority. Indexed mirror discovery retains
an exact source and account generation for each connected source. Preparing and refreshing
a read plan revalidates the owner's standing without refreshing a provider token. The
existing document permission list still decides which readers may see each copy; a
verified reader need not own its source. A replacement source is not added to a retained
plan. Worker publication checks owner and source standing again after extraction and
embedding, before committing documents or a complete listing.

The browser routes and account operations implement the connection backend, and the
dashboard's Connected accounts page starts, lists and ends a connection over them. The
CLI has no interactive connection flow. Connect routes are excluded from HTTP
tracing before request attributes or headers can be captured.

Account restore cleanup discovers raw account and connected-source history, including
replaced registrations and source-only orphan owners. It stops every proven random
Keeper key under its exact owner lease, queues every historical source id, clears only
matching current registrations, and physically deletes account and source history with
raw residue verification. Ordinary disconnect still refuses another live generation. The
cleanup runs before publication in `loom reconcile` for either restored store. For a
ClickHouse-only deployment, stop every serving process, restore its configured stores,
then run `loom restore-cleanup` and repeat with `--apply`. The
command accepts only the configured deployment and preserves its authority and cell
checks; it does not attach cleanup to the generic loader's arbitrary database or scratch
target. Recent background-worker activity refuses cleanup. Before it, both commands run
a worker-source step over every row that carries a source-worker marker, an assignment
excepted. Owner erasure writes no erasure ledger row, so the step reads the store the
restore did not touch, which already records it. After a ClickHouse restore that is the
Postgres account table: an account row stays, active or revoked, until an erasure
deletes it, and a registration names its account, so `loom reconcile` queues the copies
of a registration whose account is absent and deletes its rows, and keeps one whose
account exists. After a Postgres restore it is the directory's deleted user and the
owner's revocation, the inputs of the deletion itself: the reconcile deletes that owner's
worker accounts, challenges, reader links and worker source rows, which the registry, a
Postgres table, brought back too, again by the same cutoff rule, and asks no worker.
After a ClickHouse restore a row that names no owner or no account refuses the reconcile,
and `loom restore-cleanup`, which has no second store, refuses any row that names an owner
([backup and recovery](../operations/backup-and-recovery.md#connected-account-authority-after-a-restore)).
Native rows go because the cleanup deletes every connected row. Local completion precedes
bounded
best-effort provider revocation outside leases, and revocation failure cannot restore
credentials. Complete the separate mirror-content restore cleanup before serving;
account cleanup alone does not prove every mirror document, chunk, head and original was
erased.

A source N-1 can operate on (`shared`, `access: namespace`, with items today's config
can express) keeps today's columns as they are: `kind`, its credential in
`credential_enc` and its items in `config_json`, which N writes alongside `items_json`.
Every other source (mirrored, `connected`, `crawl`, or with an item today's config
cannot express) is stored with `kind` empty and its kind in `source_kind`, its
credential in `secret_enc` (purpose `knowledge_sources.secret`, which
`loom secrets reseal` covers) and its items in `items_json`, with `credential_enc` empty
and `config_json` `{}`. N reads `source_kind` first and `kind` when it is empty, and
`items_json` first and `config_json` when it is empty ([rolling
upgrades](#rolling-upgrades)). The mirror's documents and chunks live in
`loom.documents` and `loom.chunks` under the mirror's namespace, so the document
machinery (heads under the Postgres authority, deliveries, originals, the blob sweep)
applies unchanged. Each new table is placed in [storage layout](storage-layout.md) by
its placement rule, in the pull request that adds it: `loom.knowledge_mirrors` and
`loom.connected_accounts` are registrations read by key, so they follow
`knowledge_sources` to Postgres in wave 3 (under the Postgres authority the registry, its
push setup and the mirrors are Postgres tables, [storage
layout](storage-layout.md#the-postgres-tables)); the listing and members rows are read
by the mirror legs beside the lists in `loom.documents`, so they stay in ClickHouse. An
implementing pull request that needs another table (for a stopped source's cleanup, or a
crawl's exclusions) adds it with its placement and erasure classification.

A source's record of held writes is three keys of the JSON `detail` of its sync state
row, with no column of their own: `checks_held` (at most 500 entries, by file id for a
source Loom syncs and by the end of the copy's address for an assigned source),
`checks_held_over` and, for an assigned source, `checks_held_over_pending`. They hold
addresses, hashes, suite names, states and counts, and no text, title or link.

## Erasure and audit

What every implementing pull request must hold; each specifies its steps, leases,
statements and census keys against these, and its tests pin each one:

- Every new table is classified in `server/erasure/store/census.py`, and every table
  that can hold a person's address or a document's text is covered by an erasure.
- A namespace erasure, `namespace.delete`, `collection.delete` and `code.repo.remove`
  retire the namespace's sources first, clearing their credentials, so no turn writes
  back what the erasure took. A `namespace` or `namespace_list` erasure covers each
  named namespace's mirrors as more names of the same erasure: a scope that holds a
  mirror is erased in one pass over the named namespaces and their mirrors, and the
  census counts it the same way. After the Loom steps that erase the mirrors' rows,
  `knowledge_mirrors.forget` writes the mirrors `deleted`, so the name registered again
  gets a new mirror; the registry keeps them, so a resume or a replay after a restore
  still reaches them. A `user_id` erasure touches no mirror row (the sync writes them
  as `-`), and its census and export name none.
- A person erasure that includes a mirror line reads the mirror by every stored version
  of its documents, not their heads alone: a version below a head edited or deleted
  since the preview, which a preview of the namespace never lists, still names the
  person, and the saga purges it and its census counts it until it is gone
  ([speaker erasure](speaker-erasure.md#change-history-and-mirrors)).
- A source's record of held writes lives and dies with its sync state row: it is served
  by no op once the source is removed, reset when a source of the name is registered
  again, and deleted with the namespace's other rows of the table by the namespace's
  erasure. An assigned source's record is written only after the turn is proved again
  under the namespace's source lease, so none is written for a source a removal or an
  erasure retired. A `user_id` erasure has no step for it: an entry names no user and
  holds no content. A held put writes no audit row.
- Each namespace step resolves its mirrors once and persists `mirror_marked` in
  `loom.erasure_requests` and, under the Postgres authority, `loom.erasure_ledger`
  before counting or deleting that scope. Failure-tail verification does the same;
  if marking fails it counts nothing. The mark only moves from false to true and
  survives registry loss, resume, abandonment and restore replay. A restore promotion
  preserves the receipt, checkpoint time and pending-replay fence. Marked checkpoints
  use the high bit of their UInt64 version; they supersede stale unmarked writers
  even after a merge, while timestamps order marked writes.
- Marked `erasure.request` replies carry codes only for every caller, since the
  idempotent answer can be replayed after a role change. `erasure.status` and
  `erasure.list` carry codes only too: every caller receives zero counts, empty
  residue, no census and no verification timestamp. These placeholders never prove
  verified absence. Masking the whole receipt prevents a caller subtracting its
  namespace's counts to discover a mirror's size. Ordinary receipts keep their counts.
  Marked completion and abandonment audit rows persist no counts. Failed marked
  receipts and audit rows answer `ERASURE_FAILED` for every cause and withhold step
  progress, so a residue failure reveals no special code or failed stage. Full
  internal evidence remains available for recovery.
- An owner's deletion and a namespace erasure remove the upstream token a person
  authorized for a source worker account, which the worker's secret mount holds: the
  worker deletes it before the account row that names it goes, and the erasure fails as
  retryable until every worker the routes file names has confirmed
  ([worker account stores](mcp-source-worker-boundary.md#worker-account-stores)).
- A person's connected accounts and the sources they own, with every mirrored copy those
  wrote, are erased when an org admin asks; afterwards no source row names them.
  Canonical-person deletion runs from the required SCIM lifecycle; it never infers that a
  memory `user_id` names a sign-in subject.
- Private canonical-owner cleanup uses the exact `(org, subject, kind)` key independently
  of namespace and end-user erasure. Disconnect and deactivation fence the generation,
  clear the current credential, queue every owned source for retirement, then physically
  delete historical provider identity and credentials. They retain only an empty inactive
  canonical-owner marker. SCIM deletion removes that marker too. The canonical-owner
  census counts all historical rows, including sealed values; a failed delete, missing
  census answer or residue refuses completion. The `user_id` erasure scope continues to
  mean an end-user principal and never guesses a sign-in subject from an id or email.
  Source retirement remains queued until the existing mirror retirement worker finishes;
  account cleanup alone does not certify that every source copy or crawl entry is erased.
  Native account cleanup and its census match native connected rows only, never a row
  carrying a worker marker (`source_kind`, legacy `kind` = `mcp` or `credential_mode` =
  `worker`): such a row belongs to a worker connection, not to the native account.
  Owner erasure, which SCIM user deletion runs, erases worker rows apart: after it stops
  and revokes every account it covers, it takes each owner whose worker rows it covers
  (an owner it names, one whose native account it found, or one a verified alias ties to
  it in that owner's org, including an owner with no native account), deletes the
  owner's Postgres worker accounts, challenges and reader links, then every raw version
  of the owner's worker rows, active or not, in each namespace of the org under that
  namespace's source lease, and counts what is left in every namespace with sequential
  consistency; a row left answers 503 and a retry runs it again. A registration holds
  the owner's account row, under the namespace's knowledge lock taken shared, until its
  registry write has landed or can no longer land, so the account delete, which takes
  that lock exclusively, either comes first and the registration is refused, or waits
  and the registry scan after it finds the row. A registration whose write went
  unanswered holds the row until the write can no longer land, at most the source
  lease's TTL and its send bound; an owner erasure meanwhile may answer 503 having
  deleted nothing, and succeeds on retry. The collection's enrollment and approval
  writers and its live reads can stall or be refused in that time too
  ([source registration](mcp-source-worker-boundary.md#source-registration)). The native
  rows go last. As for the Postgres rows, a source registered at or after the owner's
  revocation cutoff is kept (its `created_at`, carried to every version, decides), and
  an owner with no revocation keeps every row. A registration's `created_at` is taken
  before its last caller check, so a cutoff that lands after that check reaches its row.
  A team reader's link to an erased source is the reader's row: it names only the opaque
  source id and stays until the reader's own deletion or the namespace's erasure. Before
  it deletes a namespace's worker rows, owner erasure queues each registration's copies
  for the mirror retirement worker, as it does for a connected source; a copied source's
  sync state lives under the mirror, which the namespace's erasure takes.
  `knowledge.source.worker_register` creates active worker rows
  ([source registration](mcp-source-worker-boundary.md#source-registration)), which hold
  no credential; every other writer writes a worker row only inactive, clearing its
  credentials, since namespace retirement rewrites active rows only.
- A person SCIM deactivates or deletes is left out of every later crawl turn and cannot
  authenticate as a mirrored reader. The copies only they presented drop out of the
  union, so the next complete turn writes an empty permission list for them and they stop
  answering reads within one sync interval: the same bound the crawl accepts for any
  permission change. They retire once the people still selected confirm the files are
  gone. Three records can still name the person by address: a source's selection names a
  selected person until an admin updates it; the group membership rows name them until
  the next complete turn rewrites them; and a copy other people still present keeps the
  permission list Drive reports, which drops them when Drive does. None of these admits
  them, since they cannot sign in. Removing the source leaves its group membership rows
  until the namespace's erasure deletes them; they admit nobody once its copies retire.
- `erasure.request` and `erasure.export` refuse an `acl-` scope for every caller, with
  auth on or off: a mirror goes with its namespace, and an export would read the
  mirror's chunks with no permission check.
- Audit rows: `add`, `update`, `rotate`, `remove`, `sync_now` as today, plus `update`'s
  item changes; `connect` and `disconnect` (subject, kind, scopes, never a credential);
  a crawl's subjects (as keyed hashes), granted scopes and member count; a SCIM-driven
  stop names the sources it stopped; an [archive import](#archive-import)'s `preview`,
  `confirm`, `cancel` and `ended`, which hold the source, the job and its counts and
  codes, never message text, with the deciding principal as the actor of a decision and
  the sync worker as that of an end.

## Rolling upgrades

- **Source media.** `transcribe` on a recording source and `audio` or `video` in a Drive
  source's `include` are refused `rollout_incomplete` until every live process runs
  `404_source_media_gate.sql`, and no source media job is queued before then. After a
  rollback, an older build's Drive turn fails on a stored `include` that names `audio` or
  `video`; its transcribe workers fail an open source media job with no transcript yet
  (`original_gone`, since no upload backs it), and its ingest workers publish one that
  already holds its transcript as an upload's document at the job's `media:` address,
  outside the source. So before a rollback the operator turns transcription off on every
  source, which ends each open job at its next run, and waits until no source media job
  is open ([rolling upgrades](rolling-upgrades.md), rule 801).
- **Clients.** A client built before `mirrored: true` declares nothing. While [the
  refusal](#the-session-rule) holds, from the first time
  `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is set until the latch is cleared, it refuses
  the client's session-content ops, `knowledge.search` and `context.pack` included, so it
  cannot pass on by itself what it read ([threat model](#threat-model)). Every other
  stored mirror leg answers it with the flag it does not read, and a live search,
  `knowledge.source.live` and the assistant answer it no mirrored text until it
  declares. A third-party MCP client, which cannot declare, is answered and refused the
  same way. Mirrored sources stay off
  (`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED`) until the operator has rolled out the
  plugins, CLI, SDKs and hooks that honour the flag.
- **Mirror readiness.** N serves per-item paths only once readiness is green, which needs
  every live replica past the per-item migration; N-1 serves them by the switch alone, so
  during a roll with the switch on they are served from N-1's replicas and not from N's
  until the fleet mark, while both read and turn a shared-credential mirror ([mirror
  readiness](#mirror-readiness), rule 994 of [rolling upgrades](rolling-upgrades.md)).
- **N-1 cannot operate on a source it must not.** N-1 reads `kind`, unseals
  `credential_enc` and reads `config_json`, and knows none of the new columns. A source
  stored with `kind` empty is one N-1 cannot use: its `check`, `rotate` and sync turn
  fail before any request and retire nothing, and N-1 syncs only sources on a trunk
  namespace.
- **A Slack source waits for N everywhere.** `add` and `update` of a `slack` source
  answer 503 `OVERLOADED` until every live process runs `237_slack_source_gate.sql`
  (rule 284 of [rolling upgrades](rolling-upgrades.md)). An `optout_reaction` is written
  only once every live process also runs the controls migration. A build that does not
  know Slack retention, rules or the reaction reads such a source's controls or rules as
  unreadable, so its turns of that source end `blocked` and read, write and remove
  nothing until it is replaced; one that does not know `optout_reaction` serves an update
  without it and names it in `ignored_args`.
- **A revoked token's purge waits for N everywhere.** The removal cause
  `credential_revoked` is written only once every live process runs
  `282_revoked_purge_gate.sql` (`REVOKED_PURGE_MIGRATION`): an older build's
  `knowledge.restore` cannot answer it. Until then a due purge removes nothing and the
  clock keeps running. The status `credential_revoked` needs no gate: an older build
  counts it as failing, shows its default badge, and counts the turn as failed rather
  than refused.
- **A Drive source's terms attestation and its copies' purge wait for N everywhere.**
  `update` answers 503 `OVERLOADED` for `kind_options.terms_attestation`, a removal queues
  no rolling source's purge, and a refused token starts no clock, until every live process
  runs `510_terms_attestation_gate.sql` (`TERMS_ATTESTATION_MIGRATION`, rule 1034 of
  [rolling upgrades](rolling-upgrades.md)): an older build's card keeps the 30-day limit
  over an attested source, its purge leg reads a shared source's card and ends a refused
  token's entry `not_rolling` and skips a removal's, whose cause it does not know, and it
  shows a running clock as a chat source's deletion date.
- **A GitHub source waits for N everywhere.** `add` and `update` of a `github` source
  answer 503 `OVERLOADED` until every live process runs `345_github_source_gate.sql`
  (`GITHUB_SOURCE_MIGRATION`, rule 657 of [rolling upgrades](rolling-upgrades.md)): an
  older build lists a kind it does not know and would drop its items on an update.
- **New Drive file kinds and comments wait for N everywhere.** An `add` or `update` that
  names `sheets`, `xlsx`, `md`, `txt`, `csv` or `html`, or sends `include_comments`,
  answers 503 `OVERLOADED` until every live process runs `291_gdrive_formats_gate.sql`
  (`GDRIVE_FORMATS_MIGRATION`, rule 526 of [rolling upgrades](rolling-upgrades.md)): an
  older build's listing fails on a kind it cannot map, and its writes leave the comments
  out at a revision the newer build then skips.
- **The new modes wait for N everywhere.** `add` and `update` answer 503 `OVERLOADED`
  (`retry_after_s`) for a source stored with `kind` empty while any live process that
  beats into the same `loom.instances` reports a schema version below the migration that
  adds the columns, or no heartbeat has been read, as rule 49 of
  [rolling upgrades](rolling-upgrades.md) does for a source's items.
- **A bot reads through no mapping on N-1.** N-1 ignores `reads_as` on
  `knowledge.source.update` and names it in `ignored_args`, its rewrite of a shared
  source drops the stored mapping, and it ignores an answer token's `reads_as_bot` claim:
  there a bot and the answers to its own token read as nobody, which reads less. N-1's
  retirement of a source assigned to a worker subject copies the history bytes, so its
  inactive row keeps the mapping. A namespace erasure N runs clears it
  (`store.retire_mapped`, and under the Postgres authority the retirement statement). One
  N-1 runs does not, and no census counts the key, so the emails and group names of a
  mapping stay in the inactive rows of a namespace N-1 erased: erase that namespace again
  once N serves.
- **Rollback and restores.** N-1 has no mirror leg, but its gate admits a wildcard admin
  token that names a mirror, its org-wide reads (insights, usage, cost, the analytics
  export) include `acl-` rows, and nothing on N-1 ages the lists. N reports the
  condition (`loom doctor`, and the schema heartbeat check above) when a process below
  the mirror migration heartbeats while `loom.knowledge_mirrors` holds a live mirror
  (one not written `deleted`), as a rolling rollback (a Helm rollback included) would
  start one. So the rollback procedure ([upgrades](../operations/upgrades.md)) stops
  every replica, stops every mirrored source and erases every mirror
  (`loom knowledge mirror erase --all`) before any N-1 replica starts. A restore of
  either store runs the same command before the deployment starts, since a restored copy
  cannot be trusted to say who may read; owners connect and add their sources again. The
  implementing pull request adds both steps and specifies the command.
- **Ownership.** In a namespace, one owner per address, found by its tag, is today's
  model, so N-1 and N agree on whose a document is; N-1 has no mirror leg.
- **Lists.** N-1 never meets a list: the build that adds the column writes none and
  carries none forward, and the first build that writes one runs beside it (rule 53).
- **`meet`.** N-1 still syncs a stored `meet` source on its turns; N skips it.
- **`cut_reason`.** A turn written by a build without the field shows no reason: that
  build moves `last_synced_at` and leaves `cut_at`, so the two differ
  ([which bound cut a turn](#which-bound-cut-a-turn)). Its list ignores both keys, and
  its pass writes `cut` alone.
- **Erasure.** N-1's erasure misses the mirror and the new tables (rule 14): run again
  with N every erasure completed while an N-1 replica served.
- **Exclusion lists.** The list is a row of a table both builds have, so it needs no
  migration. A build that does not read the row stores an excluded document a worker
  uploads through it; the next `knowledge.source.worker.claim` a build that reads the
  row answers retires that copy before the turn starts
  ([a source's exclusion list](#a-sources-exclusion-list)). A claim answered by a build
  without `excluded` names no id: the worker skips nothing in that turn and its uploads
  are answered by whichever build they reach. A worker without the field ignores it and
  uploads. A sync worker of a build that does not read the list stores a listed
  document of a source it reads itself; `knowledge.source.exclude` with that address in
  `add` retires the copy.
- **A held retirement.** The share rule adds keys to a state row both builds write and
  fields both builds accept, so it needs no migration. A commit answered by a build
  without the rule retires what it names, as that build does; it ignores `counts.absent`
  and answers no `absent_held`, which the worker reads as nothing held. That build
  names `accept_absent` in `ignored_args` and takes the request as one without the
  field: a full one only when `full` is sent with it, and none when a request already
  waits. The command line sends `full` too and reports that the field was not read. An
  acceptance that build leaves in the state row is never read, since the
  acceptance is read only as the stamp of the request that wrote it. A worker without
  `counts.absent` is held once its observations pass the share, so it retires at most
  the share in a turn. The observations a turn has carried are counted under the turn's
  id, so a commit of the same turn answered by a build without the rule leaves no count
  for the next turn.
- **Archive import.** A confirm needs no migration (rule 510 of
  [rolling upgrades](rolling-upgrades.md)): a build with the import op but no confirm
  refuses a confirm with `UNKNOWN_ARGUMENT` and writes nothing, and its turns preview
  only, leaving a queued or running job to a turn of a build that imports.
- **The share per partition** (rule 1024 of [rolling upgrades](rolling-upgrades.md)). A
  build without it ignores a `partition` and a commit's `counts.absent_by_partition` and
  judges the source whole; it lists no `partitions`, so a worker sends neither to it.
  That build counts a commit's observations in `absent_seen` alone and keeps the groups
  as it read them. When it answered the turn's first `absent` commit, the next commit a
  build with the rule answers finds no groups of the turn in the state row and measures
  them again from the documents left; when it answered a later one, the groups stamped
  with the turn stay. Either way the observations that build counted are pooled, so a
  partition's own count can miss them: the rule holds each partition to its own share
  only once every replica runs a build with it. A copy that build wrote has no partition
  and is pooled, which is the rule for a source of no partition. A `stored` page that
  build answers names no partition, so the worker puts each partitioned copy on it
  again, within `documents_per_turn`, and is answered `unchanged`, or `stored` in a
  batch.
- **Revalidation.** The rotation is a key of a state row both builds write, so it needs no
  migration: a build without the pass runs none and writes the key back as it read it,
  so the rotation pauses on that build's turns
  ([revalidation](#revalidation)). Both builds take the source's turn lease, so a pass
  never overlaps a turn of the other build. A build whose pass applies nothing moves its
  cursor past the copies reported gone or moved, which come back in the next rotation.
  It hands the setting's count whatever `take` holds and keeps `take`, since it merges
  its write over the stored entry (rule 1030 of [rolling upgrades](rolling-upgrades.md)).
- **A paused source waits for N everywhere.** `knowledge.source.update` stores a native
  source's pause only once every live process runs `365_source_pause_gate.sql`
  (`SOURCE_PAUSE_MIGRATION`, rule 708 of [rolling upgrades](rolling-upgrades.md)): an
  older build syncs a paused source and its rewrite of the row's options drops the flag.
  A resume waits for nothing.
- **The sync on every workers pod.** N runs the sync worker on every workers pod under
  the Postgres authority while an N-1 leader runs its own pass; both take the same
  per-source turn lease without waiting, so the fleet never runs two turns of one
  source, and N's pods skip a source N-1 turned within half the interval, reading the
  `last_synced_at` both builds write. N-1's prompt turns record no `prompt_synced_at`, so
  during the rollout the pods count them as recent turns, and an N-1 pass turn after an
  N prompt turn writes a newer `last_synced_at`, which counts as recent. Under
  ClickHouse-only N runs on the leader alone, as N-1 does. No gate holds the rollout
  ([rolling upgrades](rolling-upgrades.md#the-rules)).
- **Containers.** The entries are a key of a state row both builds write, so they need
  no migration. A build without them fails the turn when one container fails and
  writes the key back as it read it. A build that reads them takes the source's time
  from entries an older build's turns left unchanged, so a source that only older
  builds synced reads `behind` until a newer build's turn reads its containers again
  ([a source's containers](#a-sources-containers); rule 1021 of
  [rolling upgrades](rolling-upgrades.md)).

Each implementing pull request adds its rule to [rolling upgrades](rolling-upgrades.md),
and pins this section's N-1 behaviour with a test that runs today's `check`, `rotate`,
`remove` and sync turn over a row N wrote with `kind` empty.

## Breaks

- Mirrored sources need `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED`, which an operator
  sets once every Loom client and hook honours `mirrored: true`: a chat source's private
  channels kept for their members and a new assignment with mirrored access included.
- A deployment that holds a mirror with the setting never set, made for such a source by
  a build that set no latch at a mirror's creation, sets the latch at its next boot, or
  at the first turn that writes the mirror, so [the refusal](#the-session-rule) holds
  there from then on
  ([access follows the source](#access-follows-the-source)).
- While [the refusal](#the-session-rule) holds, every session-content op, the hook-sent
  reads included (`context.pack`, `code.search`, `code.impact`, `memory.for_file`,
  `namespace.validate`), refuses a client that does not declare `mirrored: true` in
  every org: an SDK app that has not opted in, and a third-party MCP client, which
  cannot.
- With `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` on, the per-item paths stay off until
  [mirror readiness](#mirror-readiness) is green, while a shared-credential mirror's
  copies are read and turned as before. A `settings.set` that turns the setting on while
  readiness is not green is refused 409 `mirror_readiness_red`; any other write meets the
  refusal of a setting read at startup.
- `recording` sources lose the `meet` provider.
- The gate of `add`, `update`, `check`, `sync_now` and `remove` takes `writer`, with
  `admin` checked by the handler for shared and crawl sources; `rotate` is refused for a
  connected source.
- A Slack, Linear or GitHub turn in which one channel, project or repository fails ends
  `ok`, with a code in `sync.error`, and only a turn in which every one failed ends
  `failed`. Incidents and
  failure counts do not count such a turn; the source reads `behind` once that
  container passes the freshness bound ([a source's containers](#a-sources-containers)).

## Settings

| Setting                                              | Default     | Meaning                                                                                                                                                                                                                                         |
| ---------------------------------------------------- | ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`            | 3600        | a source's listing or group members row older than this admits nobody                                                                                                                                                                           |
| `LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS`                | 500000      | a source's stored documents plus the new ones a turn writes; at it a turn tries no new file                                                                                                                                                     |
| `LOOM_KNOWLEDGE_SOURCE_ARCHIVE_MAX_BYTES`            | 21474836480 | the upload parts of one archive import together; past it a dry run is refused                                                                                                                                                                   |
| `LOOM_KNOWLEDGE_SOURCE_ARCHIVE_JOBS_MAX_PER_ORG`     | 2           | an org's archive import jobs previewing, queued, running, waiting to undo or undoing at once                                                                                                                                                    |
| `LOOM_KNOWLEDGE_CONNECTED_SOURCES_MAX_PER_PERSON`    | 8           | a person's connected and worker sources in one namespace                                                                                                                                                                                        |
| `LOOM_KNOWLEDGE_CONNECTED_SOURCES_MAX_PER_NAMESPACE` | 64          | a namespace's connected and worker sources                                                                                                                                                                                                      |
| `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED`            | false       | mirrored sources may be added once [mirror readiness](#mirror-readiness) is green; set once every Loom client and hook honours `mirrored: true`                                                                                                 |
| `LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN`      | 500         | documents one turn of a namespace source fetches, writes and retires; every turn has its own                                                                                                                                                    |
| `LOOM_KNOWLEDGE_SOURCE_SYNC_CONCURRENCY`             | 4           | sync turns one process that runs them runs at once; 1 to 64                                                                                                                                                                                     |
| `LOOM_KNOWLEDGE_SOURCE_MIRROR_DOCUMENTS_PER_PASS`    | 40          | documents a pass fetches, writes and retires for mirrored sources, apart from the namespace sources' bound                                                                                                                                      |
| `LOOM_KNOWLEDGE_PAGE_SIZE_FLOOR`                     | 1           | the smallest page a GitHub listing asks for after a page failed with a server error, a body that is not JSON or no answer                                                                                                                       |
| `LOOM_KNOWLEDGE_PAGE_RETRIES`                        | 6           | times a failing listing page is asked again at half the size before the listing is stuck; 0: at once                                                                                                                                            |
| `LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX`             | 0.10        | the share of an assigned source's copies, judged per partition, one full turn may retire as `absent`, and of a recording source's copies its store deletions may remove while it follows the store; above it none of them is retired or removed |
| `LOOM_KNOWLEDGE_SOURCE_REVOKED_PURGE_DAYS`           | 10          | days a Slack token may stay revoked before its source's copies are deleted for good; 1 to 14                                                                                                                                                    |
| `LOOM_KNOWLEDGE_REVALIDATE_ITEMS_PER_PASS`           | 1000        | copies one [revalidation pass](#revalidation) hands its kind's revalidator; 0 turns the pass off                                                                                                                                                |
| `LOOM_KNOWLEDGE_REVALIDATE_AGE_DAYS`                 | 7           | days after its last check or write before the revalidation pass re-reads a copy                                                                                                                                                                 |
| `LOOM_KNOWLEDGE_UNFURL_LINKS_PER_ITEM_MAX`           | 3           | links one item's text may have quoted; 0 turns unfurl off for every source                                                                                                                                                                      |
| `LOOM_KNOWLEDGE_UNFURL_TIMEOUT_S`                    | 10          | seconds the fetches of one item may take together                                                                                                                                                                                               |
| `LOOM_KNOWLEDGE_UNFURL_MAX_CHARS`                    | 10000       | characters kept from one quoted page                                                                                                                                                                                                            |
| `LOOM_KNOWLEDGE_UNFURL_PRIVATE_HOSTS`                | unset       | hosts unfurl may reach on a private address and over http                                                                                                                                                                                       |
| `LOOM_CONNECT_GDRIVE_CLIENT_ID`, `_SECRET`           | unset       | the shared-folder store's OAuth client; unset, those connections are off                                                                                                                                                                        |
| `LOOM_CONNECT_NOTION_CLIENT_ID`, `_SECRET`           | unset       | the page store's public integration                                                                                                                                                                                                             |
| `LOOM_CONNECT_LINEAR_CLIENT_ID`, `_SECRET`           | unset       | the project tracker's OAuth application                                                                                                                                                                                                         |

The redirect URI to register with each store is
`<LOOM_PUBLIC_BASE_URL>/v1/connect/<kind>/callback`.

## Rejected

- **Mirrored documents in the namespace itself, filtered by every read.** A missed path
  would show the document to every reader. The list sits on the document only inside the
  mirror, which no token opens.
- **A namespace per permission list.** A list changes with every share, which would move
  the document, its chunks and embeddings on each change.
- **A mirror name derived from the namespace.** Anyone could compute it, and a known
  name makes every error and refusal about it a probe.
- **A permission list per reading account within a source.** An account that read the
  list before a reader was removed would keep admitting them until its row aged out.
  Across sources each copy keeps its own list, bounded by the stale bound and dropped at
  its own source's next listing.
- **Resolving the store's groups through Loom's SCIM groups.** They hold a service's end
  users (`user:<id>`), not people's emails.
- **A separate meeting-store path.** The meeting store already saves transcripts and
  notes to the shared-folder store, with the participants' permissions.
- **`drive.file` with the picker.** It cannot read a folder's later files.
- **Incremental listings for mirrored sources.** A sharing change does not move a file's
  modification time.

## Invariants

- A mirrored document is read only through a leg that applies the permission check; no
  token reads, exports or erases a mirror by name.
- Every `crawl` and `connected` source is mirrored.
- Every permission the sync cannot trust admits nobody, and so does an `unread` list
  ([who may read](#who-may-read)).
- Every complete listing of a mirrored source reads every file's list again, and only a
  complete listing's start vouches for the lists.
- No caller-supplied host or query string reaches a store.
- A connected source stops on every path that ends its connection or its owner's
  standing ([connected accounts](#connected-accounts)), and its mirrored documents go
  with it.
- Nothing derived from a mirrored document leaves the mirror except as the four
  exceptions allow, and no mirrored source is added until
  `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is set.
- No mirror is registered before the latch is set, and a boot or a turn that writes a
  live mirror sets it ([access follows the source](#access-follows-the-source)).
- N-1 never operates on a source it cannot honour: such a source is stored with `kind`
  empty.
- Only a proved turn on an assigned source, or a job holding the source's turn lease,
  writes as the sync worker's actor. A turn's copy names the worker subject that uploaded
  it, and a mail upload's copy has an audit row that names its uploader
  ([a worker subject's turn](#a-worker-subjects-turn)).
- No copy of an assigned source is retired on the evidence of a listing that was
  partial, failed or empty.
- An agent's token claims no source outside the agent's own namespace, and a subject
  that is no agent's is assigned no source inside one
  ([where an assigned source lives](#where-an-assigned-source-lives)). A claim that
  reads the org answers only rows that name the caller's own subject.

## Source entry points

- `server/knowledge/domain/sources.py`: kinds, configs, items.
- `server/knowledge/domain/kinds/`: each native kind's spec and options, and what a
  native write stamps.
- `server/knowledge/app/source_gates.py`: the fleet gate of an add or update.
- `server/knowledge/domain/source_links.py`: the link parser.
- `server/knowledge/app/sources.py`: the ops.
- `server/knowledge/app/source_sync.py` and its kind modules: the sync.
- `server/knowledge/app/source_worker_turns.py`,
  `server/knowledge/domain/source_worker_schedule.py` and
  `server/knowledge/domain/source_worker_observations.py`: a worker subject's turn on an
  assigned source, when one is due, and the rules for an upload's payload and a
  commit's observations.
- `server/knowledge/app/source_exclusions.py`,
  `server/knowledge/domain/source_exclusions.py` and
  `server/knowledge/store/source_exclusions.py`: a source's exclusion list, its op, its
  row and what the turn ops ask of it.
- `server/knowledge/app/revalidation.py` and `server/knowledge/domain/revalidation.py`:
  the revalidation pass, its registry and its rotation.
- `server/knowledge/app/source_access.py`: the permission check and the mirror legs.
- `server/knowledge/app/connection_routes.py`: the browser consent routes.
- `server/clients/gdrive.py`, `notion.py`, `linear.py`, `recording.py`: the stores.
- `server/clients/github_issues.py`, `server/knowledge/app/source_sync_github.py` and
  `server/knowledge/domain/kinds/github.py`: a GitHub source's client, turn and kind.
- `server/knowledge/app/native_write.py`: the write a native kind's document takes.
- `server/clients/connected_oauth.py` (`OAuthClient`): fixed-provider consent, code
  exchange, refresh, account metadata and revocation requests. Calls share the caller's
  deadline, cap response bodies, refuse redirects and never retry. The caller consumes
  browser-bound state before exchange, authorizes the Loom owner/source and commits
  refresh generations; this HTTP helper neither supplies nor bypasses those checks.

## Tests

Each implementing pull request lists its own; these pin the model:

- Unit: items, links and the sources' ops:
  - The link parser on every link form and every unreadable one.
  - Item validation.
  - The query builder escaping every field.
  - A non-owner admin's `list` and `inspect` of a connected source showing `config`
    `{}`.
  - A connected source's items, and its document counts beyond those a checked leg
    lists to that admin when admitted, hidden from an admin who is not its owner; a
    non-owner admin's `check` of a connected source answering no item ids.
  - A failed read of the reader's canonical subject or emails giving the same marker
    whether or not a candidate exists.
  - A mirrored source's probe (`check`, and the `add`, `update` and `rotate` probes,
    by a non-owner admin and a crawl registrant), status, `remove` answer and a
    namespace erasure's receipt carrying no count, title, file id or address of what
    the mirror holds.
  - A crawl `update` probe by any caller answering the same code whether or not the
    file exists.
  - A crawl's status carrying no `item <n>` code.
  - A non-owner admin's `remove` of mirrored sources of 10 and 10,000 documents
    leaving the same request-side figures.
  - `add` of a removed mirrored source's name answering as for a fresh name.
  - A mirrored `add` during an open namespace erasure refused with `ERASURE_RUNNING`.
  - The mixed-version refusal, and N-1's `check`, `rotate`, `remove` and sync turn
    over a row N wrote with `kind` empty.
  - A crawl `update` by an `admin` with an org-wide role who is not the registrant,
    adding a `file` or `filter` item, accepted whether or not any crawled person can
    read it.
- Unit: a Slack source (`tests/unit/test_slack_client.py`,
  `tests/unit/test_knowledge_source_slack.py`):
  - The scope rule, the token forms, the fixed host and the refused redirect, and each
    method's draw at its documented rate (`tests/unit/test_client_draws.py`).
  - `add` refusing before any Slack request without the attestation, below the gate
    migration and for an option of another kind; every unreadable channel named.
  - An update adding a channel probing it and answering the notice without the
    attestation, writing nothing, and one naming only held channels with a switch
    writing nothing either; a channel removed as `list` answers it; `repo` on add and
    update; a lost config written back.
  - The turn's status table, the `next_due_at` it clears, and the workspace check after
    an older build's rewrite of the row.
  - MCP refusing every `add`, and an update's `members_notified: true` and
    `optout_reaction`, before the handler (`tests/unit/test_hidden_op_says_why.py`).
- Unit: governance on a Slack source (`tests/unit/test_knowledge_source_slack_gate.py`,
  `tests/unit/test_knowledge_source_slack_optout.py`, `tests/unit/test_slack_rule_meta.py`,
  `tests/unit/test_slack_speaker_suppression.py`, `tests/unit/test_slack_release.py`):
  - A turn with no gate bound failing before any request; retention on a thread's last
    message and on a day; a kept thread written without its messages past the cut-off,
    a held one whole; the walk bounded by the cut-off; the retention-returns round, its
    quota and cursor.
  - The opt-out reaction on a thread, a day's message and a re-read thread; a token
    without `reactions:read`; thread, participant and title rules on the listing, with
    names read only for fetched threads and a thread waiting when one is unread; a
    channel-day's young and old rule drops.
  - `optout_reaction` on update: the typed confirm, the scope check, the controls write,
    the notice, the audit subject and the fleet gate; the rule-scope check on `add` and
    `set_rules`; the `("slack", "optout")` release evaluator.
  - The stored-item and per-message metas the governance worker reads, and speaker
    erasure by member ID and email on a rendered thread.
- Unit: the mirror and its gate:
  - The `acl-` gate in `check_authorized` and `CachedGate`, with auth on and off, and
    for a platform admin on a read op.
  - `namespace.register` and `namespace.restore` refusing the form.
  - `erasure.request` and `erasure.export` refusing an `acl-` scope with auth on and
    off.
  - `row_reach` and `audit.list` refusing an `acl-` name with auth off.
  - `row_reach`, `row_in_scope` and `namespace_for_id` opening nothing of a mirror
    with auth off.
  - `erasure.list` and `erasure.status` treating an `acl-`-scoped saga as not found
    for an org admin.
  - `erasure.status` and `erasure.list` by a viewer, and a saga that fails on mirror
    residue, showing no mirror count.
  - `resolve_org_scope` with auth off, `every_namespace_scope`,
    `rollup_member_namespaces`, `sql_v1_agent_events` under a `*` grant and the
    analytics export leaving out every `acl-` name.
  - The insights agents and cost reads leaving `acl-` names out.
  - `audit.list` after a connected `add`, by an admin who is not the owner, showing no
    item id other than its keyed hash.
  - `erasure.export` and a `user_id` erasure's census naming no `acl-` row.
  - No row carrying a reader's `user_id` under an `acl-` name after an admitted
    reader's `get`, `search` and `ask`.
  - An erased namespace's name registered again with a new mirror.
  - N reporting a below-schema heartbeat while a mirror holds rows.
  - `audit.mirror_purges` refusing a namespace admin, an org admin and a viewer with one 403
    for every namespace before any read, and a platform admin with auth off; answering a
    platform admin the purge rows of a live and a forgotten mirror under the namespace with
    `mirror: true`, every field as written and no mirror's name, without the mirror's other
    rows or another namespace's mirror; and keeping `mirror` under a `fields` projection
    (`tests/unit/test_audit_mirror_purges.py`).
- Unit: the list and who may read:
  - The access rule of each kind, mode and `access` under both switches, a worker row
    and an `access` this build does not write stating no rule, and no rule naming a
    reader the access check refuses (`tests/unit/test_source_access_rule.py`).
  - A reader who is not a connected source's owner getting the rule without
    `later_matches`, and two sources that differ only in hidden fields answering that
    reader one rule.
  - The access check on fresh and stale listings, `unread`, group, stale group,
    domain, link-only, anyone and unknown permissions, and for a delegated token, a
    bot and an end-user token.
  - An email-shaped subject with no verified directory email, and an inheriting
    service account, seeing no `emails` document.
  - A group matched only through the owning source's members row.
  - A connected source's unreadable-list entry admitting the owner through the list's
    `owner` entry, never an email or the connection's store email.
  - A crawl `file` item of a link-only file admitting no crawled person.
  - A verified email at a domain without the identity provider's domain claim refused
    a `domains` document.
  - A crawled person who opened a link-only file only through its link not admitted.
  - A deactivated team member admitted by no `linear` list.
  - Against an `emails` document: a person's own session token and a
    `reads_as_creator` agent token admitted, a Settings-made service-account token
    (with `creator`), a delegated child of a `reads_as_creator` token other than the
    assistant's answer token, and a request on behalf of another person not.
  - A permission the store marks deleted, whose address now belongs to another
    verified user, admitting nobody.
  - An answer token delegated from the listed person's session token admitted, an
    answer token delegated from a `reads_as_creator` token admitted as its creator,
    and a token delegated from an answer token refused.
  - An assistant answer token delegated from a Settings-made service-account token
    refused an `emails` document.
  - A token with consumer `loom-assistant` and an `assistant-answer-` id but no
    reads-as claim reading as nobody.
  - A caller of `assistant.ask`, `loom_assistant_ask` or the chat route that does not
    declare the flag getting no mirrored text; an `assistant.ask` and a chat-route
    answer on a namespace with an active mirrored source and no admitted item
    answering `mirrored: true`, the chat route in its stream's first event and,
    unstreamed, in its response's first field; a plugin session flagged once its
    `loom_assistant_ask` answer carries the flag; a marked `assistant.ask` and
    chat-route row folded and masked like a marked tool-call row.
  - A `knowledge.search`, `context.pack` and `memory.ask` on a namespace with an
    active mirrored source and no admitted item answering `mirrored: true` as the
    first field; the same reads after the last mirrored source is removed, and while
    the only one listed is inactive (its owner gone, its cleanup pending), answering
    no flag and running no mirror leg.
  - A marked `memory.ask` whose candidates are all hidden making the same model and
    embedding calls as one with no candidates.
  - A caller admitted to nothing seeing the same `cost.budget_status` change over 10
    and over 10,000 hidden matching documents.
  - A file another mirrored source holds, added by a second source, written as that
    source's own copy with its own list, so the adder sees what they would with no
    other source.
  - A hidden mirrored chunk holding the query term leaving an admitted hit's
    `lexical_score` and rank unchanged.
  - A namespace whose documents are all mirrored ranking by both legs.
- Unit: the check fails closed:
  - A leg that cannot read the listing row or the owning source's registry row showing
    no mirrored document, its `degraded` naming `knowledge: mirror_unread`, and one
    that cannot read the lists, the members rows or the heads dropping mirrored
    results without the marker.
  - The same `degraded` marker for a query that matches a hidden document and one that
    matches nothing while a mirror read fails.
  - A failed list, members or heads read with one hidden candidate answering exactly
    as a query with no candidate: no marker.
  - A leg on a lagging replica that sees a fresh listing row and an older list
    admitting nobody.
  - A document missing from a complete listing admitting nobody once its listing row
    lands.
  - A stopped source's documents admitting nobody before their retirement.
- Unit: every complete listing reads the lists again:
  - A turn that finds a narrowed list rewriting the row without rebuilding a chunk,
    and one that finds the same list writing nothing.
  - A listing row landing only after its changed lists.
  - A fetch the pass bound deferred writing no list older than the listing row that
    lands after it.
  - After a person's erasure, no source's next turn writing a list or members row that
    names them.
  - A namespace source's per-pass progress unchanged by a mirror's size.
  - A large removal leaving another mirrored source's content fetches unchanged.
  - A mirror's originals surviving a blob sweep and its chunks re-embedded after a
    model change.
- Unit: the rule and its exceptions:
  - Two readers of one namespace, one admitted to a mirrored document, through the
    repository-docs listing cache and `memory.ask`'s precedent fast path: the other
    gets none of it.
  - A request a mirror leg answered keeping no argument or result-side field the leg
    shaped in its `agent_events` row.
  - A marked request's trace and exposure rows unchanged by a hidden mirrored hit.
  - A marked request, and a call made inside one, recording no knowledge-gap miss.
  - A follow-up query a mirror leg shaped leaving the embedding cache untouched.
  - A generation over a mirrored chunk capturing no text.
  - The sync's audit rows, status, pass notes and log lines naming no mirrored file id
    or address.
  - No reader but a platform admin reading the work figures on a marked row, and none
    but an org admin of the org counting it among the unpriced ops.
  - A marked request's `Server-Timing` header carrying no `ch` and no `pg` part.
  - A viewer's cost or insights read showing no per-request token spend of another
    person's marked request.
  - A viewer's `cost.summary` grouped by `user_id` and `operation` showing no single
    marked request's tokens.
  - `cost.budget_status` and `cost.summary` by a viewer reading the same before and
    after a mirrored sync pass.
  - A namespace-scoped SQL user reading `sql_v1_agent_events` and
    `sql_v1_usage_daily`, and the analytics export's `usage` rows, after another
    person's marked request, finding its spend and work only as the fold and the mask
    allow.
  - A mirrored source's document counts shown to nobody.
  - A connected source's listing state answered to its owner in standing and to no
    other reader, `unknown` and never `fresh` from a plan that was unread or failed,
    and read with no statement beyond the plan's.
  - A connected source's owner named to that owner and to the administrators of its
    namespace, and to no other reader, and the listing state of a source no person
    owns answered to those administrators alone: neither to an administrator with
    sign-in off, on a request that cannot be marked, or under a grant that cannot be
    verified.
  - `knowledge.reads` after an admitted reader's `knowledge.get` of a mirrored address
    not naming it, nor a namespace document's address read in the same marked
    request.
  - The dashboard's `knowledge.get` and the assistant's `memory.ask` of an admitted
    mirrored document answered with `mirrored: true`.
  - A later turn of a session that saw `mirrored: true` not captured; a client that
    does not declare the flag refused `knowledge.search` with 409 while mirrored
    sources are on, and answered `knowledge.get` with `mirrored: true` all the same;
    and `knowledge.source.live` refusing it without the declaration.
  - A capture hook recording no turn whose answer carries `mirrored: true`.
  - A plugin session over a collection with an active mirrored source and no admitted
    hit flagged all the same, its next turn not captured.
  - `loom` CLI output holding an admitted mirrored item, and a subagent's mirror read,
    not captured into the parent session.
  - A `loom` CLI run through a shell and a prompt-recall injection carrying
    `mirrored: true` stopping every hook of the session.
  - The CLI's `ingest-transcript` sending no declaration, at a terminal too, and refused
    with nothing stored.
  - A dashboard view of an answer carrying `mirrored: true`, with or without an
    admitted item, sending no `ui.vitals`.
  - A forked or resumed session not captured after its parent saw the flag.
  - One test over every op the registry classifies as session content, each refusing a
    client that does not declare the flag from the first time
    `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is set until it is off again and the
    mirror-erase command has run, in every org, with the switch on and off; and a test
    that collects every op the shipped hooks, their shared library and the CLI send
    without the agent choosing the content and asserts each is classed as session
    content.
  - A session with clients holding tokens for two orgs, one reading a mirror,
    capturing nothing into the other.
  - The session-content refusal holding once the switch was set with no mirror yet,
    when the deployment row cannot be read and on a replica whose view lags it, and
    lifting only once the switch is off and the mirror-erase command has deleted the
    row.
  - A mirror-erase run with the switch still on refused, a restore that loses the
    deployment row, and a mirrored `add` after either, with the refusal still holding.
  - A viewer's `insights.query` over `analysis_agent_events` after another person's marked
    request finding its tokens, cost, `model` and outcome fields only as the mask
    allows, the caller's own rows included.
  - A caller admitted to nothing seeing no work figure on its own marked row over a
    mirror of 10 and of 10,000 hidden documents.
  - A checked leg's every answer field unchanged by a hidden mirrored document.
  - The mirror-erase command cut short after deleting mirrors but before the latch
    row, with the refusal still holding.
  - An assistant memory citation from a marked `memory.ask` returned `unchecked`.
  - A viewer's `cost.budget_status` read before and after another person's marked
    request differing only by that request's folded spend, as exception 2 accepts.
  - The folded per-namespace-day row's `errors` count unchanged by a marked request
    that fails in the model call.
  - The session-content refusal of a hook-sent `context.pack` from a client that does
    not declare the flag.
  - An admitted mirrored item in `context.pack` writing no recall credit or exposure
    row.
  - A later `ingest-transcript` of a session flagged only by inheritance refused from
    an unflagged shell.
  - A session started from a flagged session's process (`claude -p` through its shell)
    flagged through the inherited marker, and a hook's `code.search` and
    `context.pack` sending nothing after the flag.
  - The owner's `reads_as_creator` token admitted to the owner-only list of a
    connected source; an on-behalf request for the owner and a token minted for the
    owner's subject without `sid` refused.
  - A `claude -p` child that read a mirror flagging its parent session, whose hooks
    then send nothing.
  - A namespace copy winning a dedupe carrying only its own chunks and scores; a
    reader only the namespace copy admits keeping it; a reader whose query matches
    only the mirror copy's revision getting that hit with `mirrored: true`.
  - A restore that drops a `loom.knowledge_mirrors` row while `acl-` rows stay in the
    documents, chunks, heads and bucket, then `loom knowledge mirror erase --all`
    deleting every one of them before the latch.
  - A non-owner admin's `sync_now` on a mirrored source with a refused item answering
    as on a clean source.
- Integration: `tests/integration/test_document_source_leakage.py`, beside
  `test_cross_principal_leakage.py`: for every leg with the check and every id-addressed
  op, a reader the list leaves out sees no mirrored document, its title, its address,
  its count or its existence, through the legs, `knowledge.reads`, `audit.list`, the
  org-wide rollups or a source's status (an admin who is not the owner included), under
  both storage authorities; a reader the list names sees it; a reader removed from the
  store's list stops seeing it after the next listing of every source that holds a copy;
  one mirrored source's retirement leaving another source's copy of the same address
  readable; a `shared` mirrored source's status, read by a viewer no list names, showing
  no per-file code.
- Integration: a `connected` source is mirrored wherever it writes; a SCIM deactivation
  and a disconnect stop the person's sources and retire their mirrored documents;
  `namespace.delete` and `collection.delete` retire the namespace's sources and clear
  their credentials.
- Unit and integration: `tests/unit/test_assigned_source.py`,
  `tests/unit/test_source_worker_ops.py`, `tests/integration/test_source_worker_turn_ch.py`
  and `tests/integration/test_cross_principal_leakage.py`: a subject that is no agent's
  is assigned a source only outside agents' namespaces and an agent's subject only in
  its own; a service account claims its sources in two namespaces with one registry
  read and one state read, and never another subject's; it is offered no source in a
  namespace its token cannot write, takes no lease there and is offered its next due
  source; a person named as worker subject claims nothing; a reader of the shared
  namespace finds the copy, and a principal of another namespace or org sees neither
  the source nor the copy.
- Unit: `tests/unit/test_source_uri_prefix.py`: an assigned source's `uri_prefix` is the
  start of every address `put` writes for it and selects no other source's copy; any
  other source answers `""`; the address example of the knowledge page is the address
  `put` writes for that source and document id.
- Integration: `tests/integration/test_document_worker_load.py`: 200 assigned sources of
  one org import, expire together, are retired by the queue and import again with no
  request refused by an org bucket; an org whose write bucket is empty does not refuse
  another org's sources; the statements of an upload that read `loom.documents` alone
  read at most its source's copies plus 1,000 rows beside 2,000 documents of another
  writer.
- Unit: `tests/unit/test_sync_write_hints.py`: a worker's `put` and the sync's own write
  run neither duplicate hint, and a caller's `knowledge.upsert` runs both.
- Unit: `tests/unit/test_source_worker_put_fields.py`: a `put`'s tags are stored after
  the copy's own three; a tag with a reserved prefix, a 33rd tag and a tag over 64
  characters are refused and write nothing; a source date outside 1970 to 2100 is left
  out and the copy is written; eight uploads of one document sent at once leave one
  live version whose tags are one upload's.
- Unit and integration: `tests/unit/test_source_worker_put_same_text.py` and
  `tests/integration/test_source_worker_turn_ch.py`: a new revision of a copy's title,
  text and tags writes one document row that names the upload's revision and link and
  keeps the copy's source date, with no embedding call and no chunk row; the next page
  of stored copies lists the copy as searchable at that revision; a changed text, title
  or tag, and a copy with no live chunks, are written whole; a turn that ended before
  the row is written writes nothing; eight uploads of one unchanged document sent at
  once under two revisions leave one live row over one chunk set.
- Unit and integration: `tests/unit/test_source_exclusions.py` and
  `tests/integration/test_source_exclusions.py`: an excluded document's copy is retired
  and its upload answers `unchanged` and writes nothing; a claim retires a held copy of
  a listed document; an exclude before, after and during an upload leaves no copy; a
  removed entry requests a full turn; an address that is no copy of the source, and a
  list past either bound, are refused and write nothing; a row that does not decode
  blocks the source and never reads as empty; removing the source, or retiring it with
  its namespace, removes its list; a `remove` made while a turn that a request started
  runs leaves that turn full and starts a full turn of its own; a caller without the
  writer role is refused by the namespace gate whether or not the source exists; a
  claimed turn names the upstream ids of the list as it is at that claim; a turn of a
  source the sync worker reads itself writes no document at a listed address and still
  retires a copy there.
- Unit: `tests/unit/test_knowledge_source_sync.py`: a sync worker's turn under a list
  that does not decode stores nothing, fetches nothing and keeps its stamp, and the turn
  after the list is written again stores the document.
- Worker: `source_worker/tests/test_sync_exclusions.py`: an excluded id is not fetched,
  uploaded or counted and takes none of the turn's uploads; it is never reported `gone`
  or `absent`; a claim answered without the field skips nothing; a second turn reads
  its own claim's list.
- Unit: `tests/unit/test_absent_share_guard.py`: a source of 1,000 copies whose listing
  loses 500 retires none and stays `ok`, with its uploads and its `gone` observations
  applied; a loss at the share is retired and one above it is held; a source of 19
  copies is not held; an engine that declares no total retires at most the share; an
  acceptance replaces a waiting request, asks for a full turn, is refused to anyone but
  the subject that assigned the source and an org admin of its org, and holds for one turn,
  whether that turn completes or fails; a listing that recovers clears the held count;
  the setting at 1 holds nothing.
- Integration: `tests/integration/test_service_worker_turn.py`: a source of 100 pages
  whose listing loses 50 keeps its 100 copies through two full turns, stores an edited
  page meanwhile, and retires the 50 in the turn after its registrant accepts.
- Worker: `source_worker/tests/test_sync_engine.py`: the commits that report absent
  documents declare the whole number the listing no longer names, and a turn told its
  retirement is held sends no further `absent` observation.
- Unit: `tests/unit/test_absent_share_guard.py`: a source of three partitions whose
  listing loses one holds that partition's copies and retires the others' losses; a
  partition under 20 documents is pooled; a source of small partitions only is judged
  whole; an observation is grouped by its stored copy, whatever the commit declares;
  an acceptance retires every held group; a put under another partition rewrites the
  copy's row and answers `unchanged`. `tests/unit/test_absent_share_partitions_sql.py`
  counts the documents per partition on clickhouse-local, and
  `tests/unit/test_ops_incidents_sql.py` reads the held partitions of the served worker
  sources.
- Worker: `source_worker/tests/test_sync_engine.py`: a put carries `partition` only to a
  server that lists `partitions`; the commits after a complete listing declare the
  absent count per partition; a partition held by name gets no further observation while
  the others are reported; a copy held under another partition is put again once.
  `source_worker/tests/test_table_reader.py`: a profile's `partition` column names each
  listed and fetched row's partition.
- Integration: `tests/integration/test_partition_absent_share.py`: a source of three
  partitions whose listing loses one keeps that partition's copies, retires a loss in
  another, names the held partition in `sync.held_partitions` and `ops.incidents`, and
  retires it after an acceptance.
- Unit: `tests/unit/test_revalidation_rotation.py`, `tests/unit/test_revalidation_core.py`
  and `tests/unit/test_revalidation_turn.py`: of 2,500 copies, a pass hands at most the
  setting, oldest-checked first, and stops at the first copy checked within the age; a
  young copy waits and an unselected one is never handed; a refused, held or invalid
  write is skipped and the cursor passes it; a pass the revalidator or the budget stops
  resumes at the first copy it did not reach; a failure, a budget store outage during the
  pass included, leaves the rotation as stored and the turn `ok`; a key a later build adds
  stays; no pass runs after a failed turn, for a mirror, for a kind with no revalidator or
  with the setting at 0; a page of retired addresses ends nothing; a whole turn runs the
  pass on its budget; `take` shrinks after a stop of either kind, to exactly what the pass
  reached when the rate or the budget stopped it behind its first copy and to half of it
  when the turn's bounds did, and doubles back after a complete pass.
- Unit: `tests/unit/test_revalidation_pass.py`: a complete pass retires a gone copy and
  a moved copy's old address once the move's aliases are written, and a move to the
  copy's own address retires nothing; an alias write that fails, or the turn's bounds
  before one, retire nothing from that move on and keep the cursor before it; a
  partial pass, stopped on the rate or the budget, applies nothing and keeps its cursor
  before the first copy it reported, and the next pass applies both; a budget that stops
  each pass on a reported copy still has it retired within three passes, and so does a
  turn's time that does; a pass whose retirements that time stops with none of its copies
  done halves `take`; `take` shrinks after a deadline and grows back; the turn's bounds
  stop the retirements before the next report; a copy no longer the source's is left and
  not counted; a held copy is deferred once, kept, and counted as held rather than
  retired; a source removed during the re-reads retires nothing; a retirement that fails
  on a later page records and counts what the earlier pages retired and deferred; the
  status block shows the rotation and the counts.
  `tests/unit/test_revalidation_child_records.py`:
  an open item's changed child record is written through its kind's write path, a closed
  item is never handed, and an unchanged one is counted and not written.
  `tests/unit/test_hold_deferral.py`: held addresses are deferred a page at a time, one
  whose retirement waits on the hold gets no second record, and one written again since
  its deferral gets a new one.
- Integration: `tests/integration/test_revalidation_ch.py`: a page reads only the
  source's own live copies, in order, past a retired one, with the condition cache off and
  near its own range with 200,000 more of the source's copies after it; a whole sync turn
  writes a changed record as a new version and retires nothing, and one whose complete
  pass has a copy reported gone and one reported moved retires the gone copy and the moved
  copy's old address, gives the new address its `moved` alias, and keeps the rest.

## Related

- [Knowledge: document sources](../features/knowledge.md#document-sources)
- [Document extraction](document-extraction.md)
- [Links and reference rules](links.md)
- [Security](security.md)
- [Sharing knowledge](sharing.md)
- [Identities and namespaces](../concepts/identities-and-namespaces.md)
- [Rolling upgrades](rolling-upgrades.md)
