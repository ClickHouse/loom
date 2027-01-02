# Access lists on worker uploads

A source assigned to a worker subject with `access: mirrored` stores each copy with the
access list the worker read upstream beside the document, and a reader reads a copy only
while that list admits the reader and is younger than the source's bound. A memory an
agent writes names its readers on the row ([Memory readers](#memory-readers)). This page
covers what a list holds, where such a copy lands, how its age is judged, and what waits
for a rolling upgrade. The assignment itself is described in
[document sources](document-sources.md#a-source-a-worker-syncs-for-an-agent), and the
turn a worker runs for it, with the `put` statuses, in
[a worker subject's turn](document-sources.md#a-worker-subjects-turn).

## What a list holds

An upload's `access` is an object with `emails`, `groups`, `domains`, `anyone`,
`checked_at`, the time the worker read the list upstream, ISO 8601 with an offset, and
optionally `discoverability`, how the document is shared ([who discovers a
copy](#who-discovers-a-copy)). The server stores it as the document's access list
(`loom.documents.access_json`), the form every mirrored source's copy carries, with
`checked_at` written in UTC. A list stored without `checked_at` or `discoverability`, as
a native source writes it, keeps its bytes.

| Wire bound                                                                                             | Answer                                                                   |
| ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------ |
| An unknown key, a time without an offset, an entry empty or past its length (320, 256, 253 characters) | 422 `VALIDATION_FAILED`; no error repeats an entry                       |
| More than 100,000 entries in one field                                                                 | 422 `VALIDATION_FAILED`                                                  |
| More entries than `LOOM_KNOWLEDGE_SOURCE_ACL_MAX_ENTRIES`                                              | `status: access_missing`, `reason: too_many_entries`; nothing written    |
| `checked_at` more than 5 minutes ahead of the server                                                   | `status: access_missing`, `reason: checked_at`; nothing written          |
| `checked_at` up to 5 minutes ahead                                                                     | stored as the server's time, so the list is never trusted past its bound |

A group admits nobody until the source's memberships are known: the access rule of a
source without an [identity stream](#identity-stream) names the limit
`groups_not_expanded`. The limit follows the option, not the reads: a source with the
stream on names no limit even while its worker reads no groups (`no_identity_reader`),
and its sync answer's `identities` shows whether the groups are being read. `anyone`
admits every signed-in reader, as it does for a native mirrored source.

## Where a copy lands

A mirrored assignment's copies live in the namespace's mirror, the namespace Loom keeps
for the copies only their own lists admit
([document sources](document-sources.md#a-source-a-worker-syncs-for-an-agent)). The
copy's address is the source's own (`source-doc:<source id>:<sha256 of the document
id>`) followed by `#<source id>`, the mark every mirror copy carries, and the copy keeps
the `source-id:` tag. The first upload that carries a list makes the mirror, under the
namespace's sources lease and with the turn proved again, so no mirror outlives an
erasure that removed the source meanwhile. Until then the source holds no copy, and
`stored` lists nothing.

A namespace source's upload never carries a list: `put` answers 422 with `field: access`
and `reason: namespace_source`, and stores nothing. A mirrored source's upload without a
list answers `status: access_missing` with `reason: absent` and stores nothing, so a copy
is never readable by the whole namespace by omission. The counter
`loom.knowledge.access.withheld` counts each such upload by reason; no log line names an
entry, an address or a document id.

A write into a mirror is private work: the request is marked mirrored, so none of its
diagnostics reaches a shared sink, and its embedding spend is filed under the mirror, as
a native mirrored source's turn files it.

A copy's actor stays `SYNC_WORKER_ACTOR`. The copy is the sync's, whichever subject the
source is assigned to, so the actor-scoped reads and the retirement paths that name the
sync's copies treat it as every other assigned copy. The source's exclusion list names a
document by its namespace address (`source-doc:<source id>:<hash>`), which a document id
gives under either access, so a switch keeps it.
`knowledge.source.exclude` refuses a mirrored source: its entries would name, to every
reader of the namespace, copies only some of them may know of.

## Per-document freshness

A native mirrored source's copies are current while its last listing is younger than
`LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`. A worker lists in turns of its own, so each
copy carries its own evidence instead: a copy is served while its list's `checked_at` is
within the source's `permission_lag_bound_s` of the read, and no listing is read for the
source. A list from a future clock, or one with no `checked_at`, is no evidence.

`permission_lag_bound_s` is set where the source is assigned: at least twice the sync
interval, so each list is read again before it expires, and at most the cap
`LOOM_KNOWLEDGE_SOURCE_PERMISSION_LAG_MAX_SECONDS` (6 hours unless it is raised). A cap
below twice the sync interval leaves no bound to send, and `loom doctor` warns of it
(`sources_capped`). A larger bound is refused with `BAD_CONFIG`, reason
`bound_above_cap`, naming the setting and its value. Left out, the bound is `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`,
raised to twice the sync interval when that is longer, and never above the cap. A source
keeps the bound it stored: every read applies the cap in force, so lowering the cap
narrows each source at its next read and raising it again restores the stored bound with
no rewrite. `knowledge.source.inspect` answers the bound reads apply as
`access_rule.permission_lag_bound_s`, with `capped: true` while the stored one is above
the cap, and `loom doctor` counts those sources (`sources_capped`). At runtime a platform
admin changes the cap (`/v1/admin/settings.set`, `loom settings set`), and the governance
journal records a raise as a widening and a cut as a restriction.

A mirrored source's turn comes every sync interval and lists every document, so each list
is read again; an upload whose text, revision and list are the copy's writes nothing, and
one whose list differs, or whose stored list is past half the bound, writes the document
row alone with the new list and keeps the chunks.

A read binds the source's mirror only while the registration the request first read is
still the latest, still mirrored, still decodes, and the caller reads its namespace; a
check later in the request drops a source whose row was rewritten since. A copy refused
only for its list's age, which the list otherwise admits the reader to, is counted
`acl_stale` in the answer's coverage, as a native source's copy under a stale listing is.

## Identity stream

A worker source assigned with `identity_stream: true` reads its users and groups in
identity turns of their own (`turn_kind: identities`), which hold the source's turn
lease, so a source runs one turn of either kind at a time, and draw on its upstream
budget under the method class `identity`. A document turn calls no identity read. Users
become entity records of the source's `identity_kind` in its namespace, under the
origin `stream:<source name>`; only an address the upstream verified becomes a record's
contact match value. A mirrored source's group memberships are stored in
`loom.knowledge_group_members` under the mirror, the group's name spelled as a list
entry is (trimmed, lower-cased), its members as verified addresses and its `read_at` the
turn's start. A mirrored source's first identity turn with groups makes its namespace's
mirror when it has none, as a document turn's first upload with a list does.

A listed group admits a reader while its row is within the source's
`permission_lag_bound_s`, the bound a copy's own list is judged by, and nobody after.
A read trusts the memberships only while the stream is on: once it is off, no
membership of the source is read and its groups admit nobody, however recent the rows.
An identity turn starts half the bound after the last whole one, so the memberships are
read again before they expire; one that did not end whole leaves `read_at` where it was,
and its unsent groups age out. The next turn after it waits `min(interval, bound / 2)`,
doubled for each such turn in a row up to 16 times, a partial turn counted as a failed
one: a source whose groups pass what one turn stores ends partial every turn. The last
page of a whole turn retires the groups it did not send. A claimed identity turn is
recorded in the source's sync state as failed until its last page lands, with the users
and groups it sent so far, so a turn whose lease lapses stays failed, waits as a failed
one does and is counted failed when the next is claimed, and the source's document turns
run meanwhile. The sync answer's `identities` shows the identity clock, how the last
turn ended, and how it recorded its users (`users_status`: `kind_unknown` when the
namespace defines no entity kind of the source's `identity_kind`).

A reader in more of one source's groups than
`LOOM_KNOWLEDGE_IDENTITY_MAX_GROUPS_PER_READER` is admitted there only by an entry that
names them. The count is stored as the source's over-cap row, the group `''`, which no
list can name: its members are the readers past the cap, or `*` when more than 20,000
are or the count could not be read. A crawl publication counts the whole membership set
it writes. The last page of every identity turn counts every live group the source
holds, which over a turn that did not end whole includes groups it did not send and only
caps more readers; a page that stores groups for a source with no live over-cap row
writes one of `*` in the same insert, so no group admits anyone before a count. The read
fetches the row in the statement that fetches the listed groups, which compares each
member with the reader's verified addresses in ClickHouse: only whether a row names the
reader, and whether the over-cap row is `*`, leaves it. A group's membership is judged
as read at the older of its own row's `read_at` and the over-cap row's, so an over-cap
row past the bound leaves every group of its source stale: a group-listed copy is then
counted `acl_stale`, and an [explanation](#explaining-access) answers
`membership_stale`. A source without an over-cap row, which only a crawl publication of
an earlier build leaves, caps nobody. A change of the setting applies from each source's
next count. An [explanation](#explaining-access) of a reader the row names answers
`group_cap_exceeded`, and of a group member while the row is `*`, `group_cap_unknown`.
Each over-cap row an identity turn writes is counted in
`loom.knowledge.access.group_cap` (`exceeded` when it names a reader, `unreadable` when
the count failed); a read keeps no diagnostic of a mirror, and a crawl publication runs
as private work, so neither counts. The cap counts a person's groups: a bot that reads
as a group its source's `reads_as` maps it to
([who may read](document-sources.md#who-may-read)) is admitted while that group's row is
within the source's bound, whoever its members, and no over-cap row applies to it.

The [governance journal](governance-journal.md#governance-field-changes) records the
over-cap row by rules of its own (`governance_fields.ROW_KINDS`), the reverse of a
group's: a new over-cap row, or a reader it adds, restricts, and the record of a new row
carries its readers; a reader it drops, or its tombstone, widens. A group's own row
widens with a member it adds and restricts with one it drops or its tombstone. A
widening of either is made again by `knowledge.source.sync_now` for a crawled source,
and by the source's next identity turn, due within half its bound, for a worker source.
While a build without the over-cap row serves, its crawl publication tombstones a crawl
source's over-cap row and journals the tombstone by a group's rules, as a restriction,
although it lifts the cap.

A build without identity turns stores a source's options without `identity_stream`
each time it assigns, pauses or resumes the source (an update of its discovery switch or
its `reads_as` mapping keeps them), which ends its identity turns, and its groups admit
nobody from that write until the stream is assigned again
([rolling upgrades](rolling-upgrades.md)).

## Default deny

What a list does not name is not admitted: an unread list, an empty one, a group whose
members are unknown. A list that cannot be decoded reads as unread. A copy whose source
cannot be verified (a row that does not decode, a replaced or removed source, a caller
without the viewer role on the namespace) is not served, and a failed read of the
evidence fails the request's mirror leg whole.

## Who discovers a copy

A list admits a reader to a copy; its class decides whether search and listing show the
copy to that reader. The classes:

| Class    | How the document is shared                |
| -------- | ----------------------------------------- |
| `owner`  | with its owner alone                      |
| `named`  | with people named by email                |
| `group`  | with groups                               |
| `org`    | with everyone of a domain                 |
| `link`   | with anyone who holds its link            |
| `public` | with anyone, who may find it by searching |

A worker sends the class as `discoverability`. A list stored without one is classed by
its widest entry: `anyone` is `link` on a source a worker uploads, whose writer classes
its lists, and `public` on a source Loom reads itself, which keeps an `anyone` or a
domain share only when the upstream lets people find the file; then `domains` is `org`,
`groups` `group`, `emails` `named` and `owner` `owner`. An unread list has none.

`knowledge.search`, every other search that reads a mirror, and `knowledge.list` leave
an `org` or `link` copy out for a reader whom the list admits only through a `domains` or
`anyone` entry: the copy is shown to a reader the list names as its owner, by a verified
email or through a group read within the bound. The filter runs after the read check of
each candidate (`ReadPlan.discoverable`), never in the discovery statements, and again
in the check search makes before it reads a hit's text and the one a listing makes before
it sends a page, so a source that turns the switch off during a request hides the copy
there too. No count moves with a copy it leaves out: a hidden copy is not counted
`acl_stale`, and an access set whose copies it hides does not admit the reader to a
catalogue card's counts or to a search's facet counts, whose access-list bound counts
only the sets that admit the reader (`ReadPlan.admits`). A read by address
(`knowledge.get` and every read that names its document) asks only the read check, so a
reader who holds the link still opens the document. A source profile's dry run
(`knowledge.source.update` with `dry_run`) takes its sample of a mirrored source from the
listing's selection, which applies this filter where it admits each copy: the proof the
dry run retains renews the read check before the answer is sent, not this filter.

A namespace administrator turns this off for one source with `discover_org_wide`
(`knowledge.source.add`, `knowledge.source.update` sent alone, or
`knowledge.source.worker_assign`, where a call that leaves it out keeps the held value). It
is stored as a key of the source's options (`options_json`), in the history bytes of a
source assigned to a worker, and only when on; a crawl source's selectors are read without
it, so its approval's scope is unchanged. On a crawl source the call also needs an org admin
of the source's org, as every change of a crawl source does
(`crawl_sources.require_operator`). On a source assigned to a worker, only the subject that
assigned it changes it (`SOURCE_MANAGED_BY_REGISTRANT`), as every other change of the
assignment. A source worker's own registration refuses it (`SOURCE_WORKER_OWNED`): its
copies are its owner's. `knowledge.source.list` and `knowledge.source.inspect` answer each
source's `discover_org_wide`, and the [governance journal](governance-journal.md) records
turning it on as a widening and off as a restriction. The class holds no content, and the
key is no row of its own, so erasure is unchanged.

A links read finds by address only the items it starts from: the item `knowledge.get`
served and, through `item_links_read.seed_refs`, the items it names, the item a search's
`linked_to` names and the items a tracker read names by ref. Every other mirrored copy it
checks is one it draws: the other end of a link, the item that asserts a link or an alias,
a search hit that `expand.links` reads and a candidate of `not_linked`. It keeps such a
copy under the same filter, once, at the check that admits the copy
(`item_links_read.visible`), after the read check and before any source is asked about the
copy, so no `recheck_unavailable` is counted for a copy it leaves out. The candidate bound
of `not_linked` counts the copies that check keeps. That check is the one behind
`knowledge.get` with `links`, the links a derived rule computes, a search's
`expand.links`, `linked_to` and `not_linked`, a tracker read's edges, the code plane's
closure, the bisect's read of an issue's causes, an entity suggestion's example, the dry
run of an entity decision and a link audit's sample. A link whose asserter or other end
the filter leaves out is not read at that node: no `degree`, `cut`, `remaining` or cursor
of the node counts it, and a walk does not go on through the copy. A copy the call names
is under the filter too where it is another item's other end: that link is not read at the
other item's node, and the copy's own node reads it only where the read's `direction`
covers the copy's end and the link names the copy by its address or by an alias the copy
asserts. The proof an answer retains renews the read check before the answer is sent, not
this filter.

A mirror's discovery statements keep the candidates whose coarse access keys meet the
reader's (`ReadPlan.discovery_keys`, the bucket keys included). A semantic leg with no
filter reads them as key ranges of the mirror's coded copy, one for each access set whose
keys meet the reader's ([access mirrors](vector-index-methods.md#access-mirrors)). Both
only prune: the read check of each candidate decides.

A report names the address of the copy it is about. `knowledge.reports.list` and
`knowledge.reports.get` show that address to a caller whom the copy's list admits now,
whatever its class: the reporter hands the address to the namespace's administrators, as
a link is handed on, and an administrator needs it to act on the report. A caller below
admin lists and reads only the reports they filed, so no other reader of the namespace
finds the address there.

## Which reads serve per-item content

A per-item item is a copy read through its own list, as above. A per-item row is a stored
row derived from such a copy, or one kept in a person's own scope. Every op that answers
content is in one of four classes (`server/operations/content.py`, `CENSUS`), and a unit
test fails on a content op without one:

| Class      | Ops                                                                                             | Per-item content when the call does not ask                                          |
| ---------- | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| `bulk`     | `memory.list`, `memory.bulk_get`, `memory.keys`, `memory.export_evidence`, `namespace.snapshot` | no item; the caller's own rows                                                       |
| `recall`   | `context.pack`, `memory.for_file`, `session.brief_get`                                          | none                                                                                 |
| `read`     | every other content op: questions, answers and reads by key or address                          | every item and row the caller's per-item check admits                                |
| `rendered` | `decision.pr_block`, `memory.instructions_plan`                                                 | none, whatever the call sends: the text reaches readers Loom cannot check one by one |

The input of every op but a rendered one takes `include_per_item`: `false` serves no
per-item content, `"own"` the rows the caller wrote and no item, `true` every item and
row the caller's per-item check admits. A rendered op takes no such field, so a call that
sends it has it named in `ignored_args`. The transport resolves the call once, after the
read scope, from the op's class, the field, the client's build and the automatic mark,
and binds the answer for the request (`server/core/per_item_scope.py`); every read takes
it from there and never reads the field. A mirrored copy follows the answer's items in
the read plan (`source_access.prepare`), on every document read and in the knowledge
section and the memory stack of `context.pack`. So does the check of a row's per-item
entries ([labels](labels.md#per-item-entries)), with one exception: under `none` items
it admits no item, so the call serves no row that carries one, but a call whose rows are
`own` and items `none` checks the items as a call that serves them, and reads each set
the check admits on the caller's own rows alone (`LabelScope.own_only`). It checks only
the sets that hold a row the caller wrote, so a call whose caller wrote none checks no
item to serve a row. A call under `none` items that counts what it leaves out also reads
each item's list as a count does, serving no copy, and only counts what it admits (below),
when its op's answer carries the count (`content.PER_ITEM_ENTRY`). A collection limit
leaves out more of them ([collection limits](#collection-limits)). The resolved `rows`
bound every label scope render of the request (`per_item_scope.rows_served`): under
`admitted` a read serves each row the check admits, under `own` only those the caller
wrote, and under `none` none, where the loader checks no item to serve a row. So a bulk
read that does not ask serves the caller's own rows, and an earlier release's client,
whose keyed read resolves to every item and its own rows, is served no row another writer
labelled with an item. Under `own`, a read of a table that names its writer binds the
caller's writer to that column: the reads of `memory.get`, `memory.bulk_get`,
`memory.list`, `memory.keys`, `memory.for_file`, `memory.proposals` (its counts, listing
and previews), the pinned and recent sections of the memory stack, and the two key reads
an evidence export and `memory.backlinks` judge links and chunks by name it. The ranked
legs of `memory.search` (the fact leg, the anchor pool, key match, the digest descent and
the chunk leg) and an evidence export's chunk page, which read embeddings and chunks that
name no writer, let in a document whose memory row of such a set the caller wrote, by the
row's key (`label_scope.OWN_ACTOR_KEYS`): a chunk in either spelling of an anonymous user
or session, and a key's point-write chunk by its agent, user and key alone. An export
keeps each chunk by the row it was cut from, judged by those key reads
([labels](labels.md#reading-labelled-rows)). The reads beside a search's legs render the
condition on the table each reads, so they keep the rows the legs ranked: the found rows'
tags and the entities the mention boost weighs on the embeddings, and the found rows'
usage, the shadow a hit's audience label is read from (`hit_labels._homes`), the status,
canonical and successor reads that hide a duplicate and name a replaced row's successor,
and, under the Postgres memory authority, the heads each hit is checked against on the
memory table. A hit names its target, so its row's tags and usage are matched in the
shadow the row is stored in, and a duplicate's canonical by its target. The read of a
chunk's parent classes that `memory.get` and `memory.ask` run after their chunk reads
takes the same condition on the embeddings. A page served from parked hits tests a fact
or anchor hit on its row's head, which names its writer, so it serves the caller's own
rows the first page ranked. A chunk of such a row reaches a page folded into its row's
hit, tested on that head, and the record and observation legs, whose condition names no
writer, rank no row of such a set on any page.
A read whose statement names neither serves none of the caller's own labelled rows: a read
by key and a search at another time are among them, and their vector leg lets none in
either ([past-time reads](../features/memory/past-time-reads.md)). The profile reads its
sections under a scope bound for its statement that serves every row the check admits
with no collection limit, and a snapshot reads its memories under one that admits every
item too; each then serves them as the call's `rows` and limits say and counts the rest.
So does `memory.list` under `own` or `false` (`server/memory/app/rows_left_out.py`): it
reads its count, or at another time its page, under `per_item_scope.checking_rows`. Such
a scope checks the items of every set it reads as a call that serves them, marks no
mirror read where the call serves no document, and notes none of its sets that carry
items on the run's read record; the read notes each row it serves with its own set, so a
write after it draws on no item of a set whose rows the call did not serve. Today's list
counts its total again under that scope, its filters with it, and counts the rows that
total holds beyond its own. A list at another time leaves out, of the rows it reads,
those its rows do not serve, so it lists the caller's own under `own`, counts those of
the keys its page covers, and counts no gap of a key it leaves out in its coverage. The
list counts the rows it leaves out instead of their documents: its label scopes check no
item for a count (`per_item_scope.counting_listed_rows`), so no left-out row counts twice,
where the profile and a snapshot count the documents of theirs. A list of a namespace
whose label scope under that scope reads no set that carries items counts no row, and a
count that fails names no number while the list still answers. Under `false`,
`memory.list`, `memory.bulk_get`, `memory.keys` and `memory.export_evidence` serve no row
that carries items, the caller's own included. A person's export (`erasure.export`) reads
no shadow for a `user_id` scope, and for a `speaker` scope serves the per-item rows of
`derived_rows`, `decisions` and `added_rows` only when its `rows` are `admitted`.

A request that serves the caller's own rows of the items its check admits, the keyed read
of an earlier release's client, leaves out the other writers' rows of those sets, and
each read that takes its scope counts their items (`LabelScope.left_out`,
`namespace_labels._note_taken`). A call at `"own"`, or a bulk read that does not send the
field, checks the sets that hold its caller's rows as a call that serves them and reads
them on those rows alone. A request under `none` items that counts what it leaves out (a
call at `"own"` or `false`, or a bulk or recall read that does not send the field), in
any read but `memory.list`, which counts rows (above), also checks the items of every
label set its scopes read, reading each item's list as a count does and serving and
marking no copy, and each read that takes such a scope counts the items of every set that
check admits: `none` leaves out each row of those sets, and `own` each row the caller did
not write. That check lets no set in, and skips the shadow of a namespace the request's
audience cut, such as one a search reads to count what the audience withheld: no
`include_per_item` serves its rows. Each item counts once, under the key a left-out
document is counted by (`per_item_scope.left_out_key`), so a document counts once whether
its copy or a memory that carries it was left out. The count follows the sets, never the
rows a read finds, so the answer is the same whether or not a row matched. A profile
render, a snapshot and `memory.list` check the items of the rows they read apart (above
and below), and the request's count takes what such a check, or the check of the sets that
hold the caller's rows, verified of an item instead of reading its list again. A set the
loader refuses unchecked (past `SHADOW_IDS_BOUND_MAX` in its shadow, past the request's
`LABEL_ITEM_ROWS_LOADED_MAX` item rows, or in a shadow whose sets one read could not load
whole), a failed check and a failed read of a set's items leave rows out that no count
holds, so the answer names no count, and so do label sets that cannot be read and, once
the gate could not verify a grant, any set that carries items the scope leaves out, since
one answer covers every grant. The shadow of a namespace the audience cut, whose rows no
count holds, takes no number away when it is capped or holds a set refused for an
unverified grant, and neither do unreadable label sets of a scope of such namespaces
alone. The count's loads take an item rows bound of their own of that size, so a count in
one scope of a call never refuses the caller's own rows in another. A request that counts
nothing and serves no such row checks no item.

A label scope counts toward the answer of a read that counts the rows it leaves out,
`memory.get`, `memory.search`, `memory.list`, `memory.keys`, `memory.bulk_get`,
`memory.export_evidence` and `context.pack` (`per_item_scope.counting_rows`), and of any
other read of the call that counts, such as a search's document count, which then holds
the memories its memory legs left out. They answer the entry with `left_out: null` when
the scope's load left rows out unchecked, even where it counted none. `memory.get` and
`memory.search` count from their start (`per_item_scope.counting`), so under a scope that
counts they answer the entry, 0 when nothing is left out, and a key or a query whose only
match is a row left out answers as one that matches nothing, the entry included.
`memory.bulk_get` answers a key whose row its rows leave out as missing. `memory.keys`
leaves out the rows `memory.list` leaves out under the same scope. A read that counts
nothing, such as `knowledge.get`, answers no entry for what its label scope leaves out.

A content op that serves a mirrored copy makes a per-item read of it, whatever the call
sent and whichever client made it: the request's record takes the copy as an item read,
so a write the reader makes after it is kept or labelled for that copy ([per-item
reads](labels.md#per-item-reads-and-attribution)). A search hit and a knowledge passage of
a pack or a stack name the copy by its original's namespace and address and are recorded
by the mirror row that stores it; `knowledge.get`, `knowledge.outline` and
`knowledge.synthesize` record the copy they read. A search records each copy it ranked
for its page, before the page is cut, so the record holds every copy the answer serves
and may hold one it leaves out. So an SDK's automatic read at `true`, or a previous
release's read, records each copy it is served; a read under `"own"` or `false` serves no
copy and records none. `GET /v1/knowledge.download` is not an op and records no read, a
copy's or a namespace's: a write after a download is not attributed to the copy it served.

The document search of `knowledge.search`, `search.query` and `context.pack`, the
knowledge passages of the pack's memory stack and the profile render count what the call
leaves out, and the answer carries one `applied` entry, `{field: "include_per_item",
requested, served, reason: "left_out", left_out}`. `served` is `{items, rows}`, the
answer's items (`none`, `admitted`) and rows (`none`, `own`, `admitted`), with
`own_sections` when the call served profile sections the caller wrote whose labels carry
items. `left_out` counts the left-out copies
a search that served them would gather before the page is cut
(`source_search.count_left_out`): on each leg, the first ones its statement ranks that
the caller's per-item check admits and search would show, as many as a served leg takes,
of no document among the ordinary heads a served pass reads beside them
(`LegPools.serving`). The bound falls after the check, as it does for a served copy, so a
copy the caller cannot open takes no place in it. The count reads no copy's row, so
where a served read decides by the copies it found, a call that sends `true` can gather
a different number:

- A search that reads its private namespaces first (`namespace_scope: all_mine`) reads
  its public ones when no ordinary hit answers the query, and counts their copies too. A
  search that served the copies stops there when one of them answers it.
- The knowledge passages of the memory stack count at their first width. A stack that
  served the copies reads its wider width when the agent's rules or the noise filter
  leave one of them out.

The entry is sent with 0 when nothing was left out, so an answer reads the same whether
or not a copy the caller cannot open matched, and with `left_out: null` when a read of
the count failed, since a partial count would read as exact; so does a read that counts
and does not finish, such as a pack section that fails or that its `deadline_ms` cuts. A
call counts when it leaves per-item content out by its class or by sending `false` or
`"own"`; one that sends `true` counts only on a `bulk` or `recall` op, or when the
client marks the read automatic (below), and never from a person's dashboard session or
on a person's export (`erasure.export` of a `user_id` scope), which no collection limit
bounds. An export of a namespace or a namespace list that sends `true` resolves as any
other `read` call: it takes the limits and counts only when the client marks it
automatic. Other reads count nothing and answer no entry.
Under a scope that serves no item, only a read that counts binds the sources it leaves
out (`counts_left_out` of `source_access.prepare`), and only its plan marks the call
counted (`ReadPlan.counting`). Any other document read reads no mirror and counts
nothing, so a call whose other reads counted answers `left_out: null`.

The count reads the mirror but does not mark the request ([the
mark](document-sources.md#the-mirror)): it serves no copy, counts only copies the
caller's own check admits, each one the caller may read, runs as private work, so no
log, trace, metric or cache records what it read, and its number reaches the answer's
`applied` entry alone. A call that leaves the mirrored copies out is not marked whatever
the mirror holds, so the mark tells nothing either.

Two request headers change how a call resolves:

- `X-Loom-Read: automatic` marks a read a client makes on its own, as a plugin hook or
  an SDK recall callback does. A marked call that sends `true` takes the `recall`
  collection limit and counts, as a `recall` call does. The SDKs send it from
  `automatic_read` (`automaticRead` in TypeScript and Java), with `include_per_item` set
  to the client's `automatic_per_item`, `"own"` by default. The recall callbacks and
  knowledge readers of the LangChain, LlamaIndex, Haystack, DSPy, CrewAI, AutoGen, AG2,
  Microsoft Agent Framework, Google ADK and Pipecat adapters read through it ([the
  list](../features/integrations/frameworks.md#per-item-content-in-automatic-reads)),
  which `tests/unit/test_sdk_automatic_reads.py` checks in their sources. So does every
  read a framework store, session or chat memory makes of its own rows, which
  `tests/unit/test_store_own_scope_reads.py` checks in the sources and
  `tests/integration/test_framework_stores_per_item.py` over HTTP. Under `"own"` those
  reads serve each row that carries per-item content which the token's writer kept or
  labelled and the check admits, and leave out every other one; under `false` they leave
  out every such row; under `true` they serve each one the check admits.
  `tests/integration/test_sdk_per_item_recall.py` checks the memory recalls the same
  way. A store warns of a save the answer kept where its reads leave it out: under
  `false`, which serves no kept row, every one, and under `"own"` and `true` one in
  another namespace, or, for a store whose reads keep to one user, one under another
  user. A `memory.get`, `memory.list` or `memory.bulk_get` takes the token's own kept
  rows under any user (below). The Haystack store's get of a document by its URI is the
  one read of a store's own rows that sends neither the header nor `include_per_item`:
  `knowledge.get` is an op with a contract, so the SDKs raise when a server a release
  behind names its `include_per_item` in `ignored_args`. Sent with neither, a
  `knowledge.get` serves every row the caller's per-item check admits, its own kept rows
  among them, so that store warns as under `true` whatever its setting.
- `X-Loom-SDK: <client>/<version>` names a first-party client's build: the Python,
  TypeScript, Go, Ruby, Rust, Java and .NET SDKs (`loom-py`, `loom-ts`, `loom-go`,
  `loom-ruby`, `loom-rust`, `loom-java`, `loom-dotnet`), the Claude Code and Codex
  plugins and the code hook package (`loom-claude-code-plugin`, `loom-codex-plugin`,
  `loom-code-hook`), the Hermes provider (`loom-hermes`), the n8n nodes (`loom-n8n`),
  the dashboard (`loom-dashboard`) and the server package's `loom` command (`loom-cli`),
  the last two with the server's version. A build at or above its client's entry in
  `client_build.PER_ITEM_RELEASE` is of the release that serves these defaults. Over
  HTTP, a call that names no such build (an absent or malformed header, a client the map
  does not name, an earlier version) and sends no `include_per_item` on one of the reads
  an earlier release's stores and hooks make on their own that can serve a labelled row
  (`client_build.EARLIER_AUTOMATIC_READS`: `memory.get`, `memory.search`,
  `memory.proposals`, `memory.user_corrections.list`, `session.brief_list`,
  `knowledge.search`, `knowledge.list`, `knowledge.get`, `conversation.get`,
  `conversation.threads`) is served every item its check admits and only its own rows,
  and counts what that left out. The list also holds the code reads that carry lessons
  (`code.search`, `code.symbol`, `code.outline`, `code.read`, `code.grep`,
  `code.callers`, `code.callees`, `code.enclosing`, `code.edit_context`, `code.impact`),
  `namespace.validate` and the reads that serve a tracker record
  (`tracker.duplicate_check`, `code.bisect_candidates`). Of their rows that a label with
  items carries, those whose table names their writer (`loom.memory.actor`, and the
  embeddings and chunks keyed to a memory row: a lesson, the personalization of a code
  search, a check's sample) are served to that writer; the rest, a tracker record among
  them, are counted in the entry. `namespace.validate`'s `event_stale` check reads a
  memory's refs under the namespace's own name, so it samples no row of the derived
  shadow. Each answer carries the `include_per_item` entry,
  counted from the start of the call (`per_item_scope.counted`,
  `tests/unit/test_earlier_client_reads.py`). Over HTTP, a
  `memory.get`, `memory.list` or `memory.bulk_get` that names no such build and sends no
  `include_per_item`, as an earlier release's stores read
  (`client_build.EARLIER_STORE_READS`), takes the token's
  own kept rows under any user as an automatic read at `"own"` does (below), unless a
  dashboard session sends it: no store reads through one. No other op takes them that
  way, the reads built on those three (`procedure.list`, a procedure's value) included.
  The same read that sends `"own"` is served as this release's clients send it: it takes
  those rows only when it is marked automatic.

An MCP tool call reads neither header: a model chose to make it, so it is never
automatic and never an earlier client's read.

Each entry is the first version of its client past every release tag: the next minor
above the highest version any tag gives it (`tests/fixtures/previous_release.json`,
written by hand with `make previous-release`). The Go, Ruby and Rust SDKs keep their
version across server releases and carry their entry in the tree. The Python and
TypeScript SDKs, the dashboard and the `loom` command carry the server's version, which
only the release pull request sets, so `scripts/release/prepare.py` refuses a release
below their entry, in its `bump` and in the tag run's `check`; until that release a build
from `main` names the release already out and is served as an earlier client, which
serves less. A client whose released builds sent no header (the plugins, the code hook
package, the Java and .NET SDKs, the Hermes provider and the n8n nodes) takes the version
at which it first sends one. `tests/unit/test_client_build_headers.py` fails on a client
directory that neither names its build nor says how its requests reach the server.

A profile render (`profile.render`, the profile section of `context.pack`, the profile
layer of `memory.stack`, and so of the pack's memory stack, and the profile the MCP
session primer inlines) reads every section the caller's per-item check admits, serves a
section whose label carries items as the answer's rows say (under `"own"` only one the
caller wrote, under `none` none, and under a limit that refuses the caller none another
writer wrote whose set carries a refused document) and counts the sections it leaves out
in the same entry by the documents their label sets carry, under a limit only those it
refuses (`profile._left_out_keys`), each once however many sections, memories or copies
of the request carry it; a failed read of the sets' items names no count. Under a scope
that serves no document and counts (`"own"`, `none`), a check under that scope would admit
no item, or under `"own"` only those of the caller's own rows, so the render would not
read the sections it counts. When the namespace's shadow holds a label set that carries items, the render first
reads the label sets the namespace's profile sections carry, and checks the items of those
sets alone under a scope bound for that (`PerItemScope.checks_rows`); when they carry more
sets than one shadow's term binds (`SHADOW_IDS_BOUND_MAX`), it checks every set, as any
read does. That scope serves no copy, so the answer is not marked `mirrored: true` ([session
rule](../features/integrations/claude-code.md#per-item-content-in-automatic-reads)), and
the request's record of its reads takes the sets of the sections the render served, not
every set the check admits. A `namespace.snapshot` under `"own"` or `false` checks the
items of every row it reads under such a scope too, and is not marked either. The entry's
`served` names the caller's own such sections it served (`own_sections`). A `memory.stack`
answer carries no `applied`, so a direct call that sends `false` or `"own"` leaves such
sections out without a count.

The profile the MCP session primer inlines is a read the server makes on its own, in every
surface that serves the primer (`initialize` and `server/discover` instructions, the
`loom` prompt, `loom://primer` and `loom_activate`). Its render binds its own scope
(`per_item_scope.primer_scope`): a `recall` read under the connection's
`?include_per_item=` (`per_item_scope.connection`), or under `"own"` when the URL names
none. So `true` takes the `recall_per_item` limit, and the documents of the sections the
scope left out are counted in one line that ends the profile, which points at
`profile.render`. A tool call on the connection reads its own field.

An `assistant.ask` answer's tool calls are requests of their own on the in-process MCP
connection of the assistant toolset. Each call of an op that takes `include_per_item`
carries the value the answer's scope was resolved from, whatever the model sent, as the
answer's other forced arguments do (`Tools.forced`), and so does the body of each read
the answer makes for itself, such as its catalogue.

A write kept for its person is filed under the person's user, so an erasure of that user
reaches it, and a framework store reads under the user it names, or under none. So an
automatic `memory.get`, `memory.bulk_get` or `memory.list` at `"own"` or `true` by a
caller that reads as a person (`run_reads.person_read_as`) also serves the rows of the
namespace's derived shadow its writer actor wrote whose label holds that person's kept
entry, whatever user it names (`per_item_scope.OwnKept`, `sql.user_sql`). So does one of
those reads that an earlier release's client sends over HTTP with no `include_per_item`
and no build at or above its client's entry, as that release's stores read, which mark
none: they read their kept saves back as this release's do. A kept row's label carries the
items it was drawn from, so only a read that serves the caller's own per-item rows can
serve one: at `"own"` each set the check admits is read on the caller's own rows alone
(`LabelScope.own_only`), which the kept term's writer is, and a read at `false` takes no
such term. The term is added only where a label set the caller reads of that shadow holds
the entry, or the shadow is capped (`sql.own_kept_read`,
`LabelScope.kept_person_entries`), so a read with no kept row to find reads what it read
before. A set whose items' lists admit the caller but a collection limit refuses it, such
as `recall_per_item: off` on an automatic read, is read on the caller's own rows alone,
and its kept rows are the caller's own, so they are read back too. Where it is added, the
read reads every row its agent holds in that shadow, of every user: the term matches a row
by its label, not by a sort key column, so its cost grows with the agent's shadow rather
than with the caller's kept rows. That bounds it: the shadow holds only labelled rows, and
the namespace's own rows are still read by the sort key under the user the read names, as
the term's condition on the shadow is false for them. Each store's read at `"own"`, the
default, by a person whose writes kept a row there pays it. A key held both by the user it
names and in a kept row answers once, with that user's row: `memory.get` looks the kept
row up only after its reads of the user's row under the agent and under any agent miss,
and `memory.list` picks one row of each key under an agent and session and counts the keys
(`one_per_key`, `KEYS_COUNTED`). A `memory.delete` of a key by such a token, automatic or
not, also removes the caller's own kept row of the key under the same agent and session,
after both rows pass the lock, ownership and protection checks, so a store deletes what it
reads back. When the kept row's tombstone is refused once the user's row went (a protection
placed since the check), or its record cannot be written, the delete answers a plain
`BACKEND_UNAVAILABLE`, not the refusal, which says nothing changed. A delete Loom makes in
process, such as the forget step of `memory.set_from_messages`, reaches no kept row. That
get and that delete look the kept row up alone (`get_by_key`'s `own_kept_only`), so a row
of the user they name never hides it. The term adds only rows the caller wrote, filed
under its own person, inside the label scope and the token's read scope, so it crosses no
tenant or user boundary, and it stores nothing: a build without it reads and deletes such
a row only under the person's user. A store at `"own"` or `true` against such a build
neither reads such a save back under another user nor warns of it. During a rolling
upgrade, a store's delete that such a build serves leaves the kept row, so the store reads
the row back from a replica that runs the term until it deletes the key again.

A `memory.get`, `memory.list` or `memory.bulk_get`, of the present or of another time,
that serves a row of a derived shadow written by another principal, whose label set
carries items or whose label holds a person's kept entry, marks its answer `mirrored` as
a read of a mirror does (`label_scope.foreign_per_item`, `per_item_marks.served`,
`past_time.served_answers`), so a client's session protection stops its automatic
capture; where no request holds the mark, those rows are left out. Only a read that
serves every row the check admits (`Rows.ADMITTED`, such as one at `true`) serves such a
row: one at `"own"` serves the caller's own per-item rows alone and one at `false` none,
so neither is marked by this rule. A read at `true` that checks a row's per-item entries
against the mirrors that hold its items is marked by that check, whoever wrote the row;
this rule ties the mark to the row served, and marks nothing for a principal's own kept
or labelled rows. A call addressed by a row's id that answers as for an id no namespace
holds serves no row, and an answer that serves no row carries no `mirrored` mark: the
call's mark returns to what it was before its lookup by the id
(`request_work.drop_row_namespace`). A read that serves the caller's own per-item rows
alone, at `"own"` or as an earlier client's read that serves items and only its own rows,
checks the items of the label sets holding them without marking its answer
(`PerItemScope.checks_rows`); a mirrored copy it serves marks it as any read of a mirror
does. Each entry of those reads carries its row's `label`, as `memory.get` answers it
([labelled outputs](labels.md#labelled-outputs)).

Outside a request the transport bound (a route outside the op endpoint, the MCP primer's
resources and prompts apart from the profile they inline, a worker), a read serves no
per-item content and counts nothing.
`GET /v1/knowledge.download` binds the `read` class beside its read scope, from the same
caller facts the op endpoint resolves, so a mirrored copy is downloaded under its list,
as `knowledge.get` reads it.

A person's dashboard session is the token one of the dashboard's three sign-ins minted,
the identity provider's, the password one and self sign-up, each with the claim
`cl: "dashboard"` (`server/auth/sign_in_client.py`); no other mint writes it, and a
token minted from another does not inherit it. The claim says how a token was minted, not
which program holds it: a program given such a token, or a person's password to mint one,
reads as that person's dashboard. A token without it, from a CLI login, a service account,
an agent, a delegation or an earlier server, is no dashboard session.

### The census

`server/operations/per_item_census.py` classifies every surface beside the ops under the
same rules. A bulk or export read serves no item unless asked, and of the rows that carry
one at most the caller's own; any other read serves what the caller's per-item check
admits; a surface whose readers Loom cannot check one by one serves no row that carries a
per-item item:

- The SQL views: each `sql_v1_*` view either emits memory rows, versions, conversation
  turns or memory keys, and every row policy of it leaves out the mirrors and the derived
  shadows (`naming.not_reserved_sql()`), or carries none of them (`sql_v1_runs`,
  `sql_v1_usage_daily`).
- The commands that publish what they read: `loom export` and the Repairs page's snapshot
  download, whose reads are bulk reads sent `include_per_item: false`, and
  `loom pr decisions` and the plugins' `loom-pr-decisions` and `loom-instructions`, which
  read rendered blocks. Any other op of the census such a command's source posts says why
  none of its rows reaches what the command publishes (`Command.unpublished`): the
  export's namespace listing gives the bundle only the namespaces' names. The plugins'
  `loom-brief`, `loom-memories-waiting` and `loom-runs` publish nothing: each shows what
  it reads only to the person who runs it (`CALLER_COMMANDS`).
- The operator commands: `loom entity-export` writes the entity graph, which takes nothing
  from a row a label set names (`graph_holders.derives_graph`).
- The webhooks: a change in a derived shadow raises no memory event, and the task inbox
  webhook sends no labelled line.
- The recall reads the server makes on its own: the profile the MCP primer inlines binds a
  recall read's scope (`per_item_scope.primer_scope`), the caller's own sections unless
  the connection sends `include_per_item=false`.

`tests/unit/test_census_classes.py` fails on a content op without a class
(`per_item_census.complete()`). `tests/unit/test_publication_commands.py` fails on a
command of the scanned sources that names an op of the census and is in neither table,
and on a publication command's read that is neither a bulk read sent `false` nor a
rendered block and gives no reason. `tests/unit/test_per_item_census.py` fails on a view
left unclassified or a row policy of a view that emits rows without the predicate, a
surface beside the ops that names no function keeping its rule, and a read earlier clients
make on their own that can serve a labelled row and is not in `EARLIER_AUTOMATIC_READS`.
The earlier clients' reads are `reads` in `tests/fixtures/previous_release.json`: the ops
the newest release tag's sources name, directly or through an SDK method that posts one
(the TypeScript agent's `recall` posts `memory.search`), and those any build of the
coding-agent plugin below its entry named, since the plugins install from the default
branch rather than from a tag. A new plugin entry fails the test until
`make previous-release` reads the builds below it. The reads that serve no such row as
those clients call them, such as `collection.list`, `task.counts` or a count-only
`conflicts.list`, say why in `EARLIER_READS_WITHOUT_ROWS`.
`tests/unit/test_per_item_scope.py` fails on a primer profile that binds another scope
than a recall read's.

### Collection limits

A call that sends `true` takes a clamp: the `recall_per_item` limit on a `recall` op or
an automatic read, and the `bulk_per_item` limit on a `bulk` op, both on an automatic
`bulk` read. A dashboard session and a person's export take none. Each collection sets
its own in its directory row (`loom.namespaces`, under the Postgres authority its head),
and '' reads the deployment's `knowledge_recall_per_item_default` or
`knowledge_bulk_per_item_default` (`per_item_limits.limits_for`). `any` admits every
caller, `people` a caller with a person behind its credential (`person_behind`: a
sign-in, a token that reads as its creator, even one an agent holds, or a root token that
is no service account and acts for nobody else), and `off` none; a value the build does
not know reads as `off` (`per_item_scope.served_limit`). A `read` op called without the
automatic mark, such as an agent's own `knowledge.search`, takes neither limit. No `bulk`
op plans mirrored sources, so `bulk_per_item` binds only the rows that carry per-item
entries a bulk read serves, which only a bulk call that sends `true` serves.

The read plan applies the clamp after it maps the sources (`source_access._clamp`): each
source whose registering collection sets a limit that refuses the caller is served to no
one, and a stale one is dropped. A read that counts what it leaves out (`counts_left_out`)
binds those sources to `left_out_sources` and notes the limit
(`per_item_scope.note_clamped`), and its entry then answers `reason: "clamped"` with the
limit in `setting`, the recall limit first. Any other read, such as `memory.stack` or a
repository's document search, drops them and notes nothing, so it counts nothing and
answers no entry whether or not a limit refused a collection. It is decided by the sources
the plan binds, never by a copy, so the answer is the same whether or not a copy matched;
the count of the left-out sources is the same count as above, of copies the caller's own
check admits. The limits are read once a request, from a replica that has every change
of the row, and every plan of the request takes that read (`per_item_scope.limits_read`);
nothing keeps it past the request, so a narrowed limit binds from the next one. A failed
read serves no copy, notes `mirror_unread` and names no count. The memory stack of
`context.pack` counts the left-out copies of a plan it serves from, as the document search
does. A failed count answers `left_out: null` and fails only a plan that serves no copy:
a plan that serves the admitted collections' copies keeps serving them, each checked by
the served pass's own reads, which fail closed.

A row whose label carries per-item entries takes the clamp through the check of its items
([labels](labels.md#per-item-entries)): `item_check.check` checks the items' lists through
a plan that takes no limit (`source_access.prepare` with `clamps=False`), then answers
apart each admitted item whose collection sets a limit that refuses the caller
(`source_access.refused_collections`). A row that carries such an item is left out of the
read unless the caller wrote it: its set is read on the reader's own rows alone
(`LabelScope.own_only`), on the reads whose statement names the memory table's writer
column: `memory.get`, `memory.bulk_get`, `memory.list` of the present in either order
with its count, `memory.keys`, `memory.for_file`, `memory.proposals` with its counts, the
pinned and recent sections of the memory stack (`memory.stack`, and `context.pack`'s
stack), and the two key reads an evidence export and `memory.backlinks` judge links and
chunks by; and on the reads of embeddings and chunks that find a document's writer on its
memory row, by the row's key (`label_scope.OWN_ACTOR_KEYS`): the ranked legs of a
`memory.search` of the present and an evidence export's chunk page. So a search finds the
caller's own memories of such a set, and an export keeps their links and chunks. The reads
among them that serve rows select each row's label columns, so the run's record holds the
set of each row they serve ([recording the labelled rows a run
read](labels.md#recording-the-labelled-rows-a-run-read)), and a write drawn from them
carries those rows' items. The profile render and `namespace.snapshot` load their label
scope with no limit, read every writer's rows of such a set and leave out another writer's
themselves, by the sets whose items the limit refuses (`profile._refused_sets`,
`snapshot_rows.read_namespace`).

Each read that takes a scope holding such a set counts what the limit took out of it
(`namespace_labels._note_taken`): the items of those sets that the limit refuses
(`LabelScope.left_out`), each of which the caller's own check admits, under the key a
left-out document is counted by (`per_item_scope.left_out_key`), so an item counts once
whether its rows or its copies were left out, and it names the limits that refuse them
(`LabelScope.clamped`, `note_clamped`). The profile render counts the refused documents
of the sections it leaves out and a snapshot those of the sets it reads, under the same
key; each names the limit the same way. The answer of `memory.list`,
`context.pack`, `profile.render` and `namespace.snapshot`, which count what they leave
out, then carries `reason: "clamped"` with the limit in `setting`, and so does the answer
of a call whose other read counts, such as a search's; a call whose reads count nothing,
such as `knowledge.get`, answers no entry. It is decided by the sets the scope reads,
never by the rows a read finds, so the answer is the same whether or not a row matched,
and the count holds such an item even when the caller's own rows of it were served. A
scope that holds no such set counts nothing. A failed read of the limits admits no item
and marks the answer the server's, as an unverified item check does; it, and a failed read
of a set's items, name no count.

## The fleet gate

A build before the gate migration reads a list that carries `checked_at` as unread, and
its rewrite of a copy would drop the list. So the mirrored write paths wait for every
live process, in every deployment, to run the migration (`machines.fleet_at` of
`ACCESS_LISTS_MIGRATION`, an unread fleet counting as behind):

- `knowledge.source.worker_assign` and its preview refuse `access: mirrored` with 503
  `OVERLOADED`, `reason: rollout_incomplete`, retry after 30 s, and write nothing.
- A claim offers no mirrored source, and counts none as waiting, until then.
- A claim names `access_lists` among its `server_features` once every process stores
  lists, so a worker can tell a server that stores them. The source worker sends a list
  only to a server whose claim names the word, and only on a mirrored turn; it uploads
  no document that carries a list to any other server, and counts it `withheld_n1`
  ([the engine's access lists](source-mapping.md#access-lists)). A worker release
  before that sends no list, so each upload of a mirrored source's turn is answered
  `access_missing`, and its turn ends at the first one, storing nothing.
- `ops.capabilities` answers `access_lists: enforced` then, and `pending` before.

With `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` off, `knowledge.source.worker_assign` and
its preview refuse a new `access: mirrored` assignment, or a switch of a namespace source
to it, with 422 `BAD_CONFIG`, `reason: mirrored_sources_off`, and write nothing; a
resent mirrored assignment is taken, so its worker keeps its turns. `ops.capabilities`
answers `mirrored_sources: false` then.

The dashboard offers the mirrored choice only while `ops.capabilities` answers `enforced`
and does not answer `mirrored_sources: false`, and `loom knowledge source assign` exits 1
when the server names `access` in `ignored_args`.

A second gate, `DISCOVERABILITY_MIGRATION` (`310_discoverability_gate.sql`), covers the
class and the switch, which a build before it does not read: it reads a list with a key
it does not know as unread, rewrites a source's options without `discover_org_wide`, and
reads a crawl source's selectors beside the key as unavailable. Until every live process
runs it, an upload's `discoverability` is left out of the stored list, which is then
classed by its entries, and turning `discover_org_wide` on answers 503 `OVERLOADED`,
`reason: rollout_incomplete`, retry after 30 s; turning it off, and the `dry_run` of
`knowledge.source.add`, do not wait, while `knowledge.source.worker_assign_preview`
waits as the assignment does. The first upload of a document after the gate stores its
class, since a list that differs from the stored one rewrites the document row alone.

## Rolling upgrade

A mirrored assignment exists only once every process stores lists, so no previous build
serves one. A previous build that rewrites the registry row of a namespace assignment
writes what it read; a namespace assignment's stored registration holds no bound, so
the rewrite keeps it whole. The namespace assignments of a previous build keep working
unchanged beside the new one.

A previous build serves per-item content as before: it reads no `include_per_item`,
names it in `ignored_args` and answers no `include_per_item` entry. No row carries
per-item entries yet, so a mixed fleet serves no more per-item content than either build.
From the deploy on, neither the knowledge section nor the memory stack of `context.pack`
serves a mirrored passage to a call that does not send `include_per_item: true`.

A previous build reads no collection limit, so it serves per-item content to a clamped
call as `any` would. A collection's limit changes only once every live process runs
`per_item_scope.LIMITS_MIGRATION` (503 `OVERLOADED`, `reason: rollout_incomplete`, retry
after 30 s), and a deployment default narrower than `any` is refused at save until then
(409 `fleet_not_ready`, `setting_gates.FLEET_GATED`). A previous build names either limit
in `ignored_args` of `collection.settings_set`, which the SDKs and the dashboard report as
not applied; a call that sends only the limits sends no setting it knows, so it refuses
the call with a 422 and stores nothing. A rollback leaves the columns, which the
previous build neither reads nor enforces; its writes of a collection's row keep them,
since each rewrites the whole row it read, so the stored limits bind again once the
current build serves, with no step for an administrator.

Search and listing hide `org` and `link` copies from the deploy on, without waiting for
the gate, since the class of a list stored without one is derived on read; a previous
build still serving during the rollout hides nothing, as before. A row a previous build
rewrites loses `discover_org_wide`, which hides the copies again. Before a downgrade to a
build before the gate, turn the switch off on each crawl source that holds it: the older
build reads that source's selectors as unavailable, and its crawl stops.

## Switching who reads a source

The subject that assigned a source switches its access by sending the assignment again
with the other `access`; a call that leaves `access` out keeps the source's access and
bound (`_kept`), so a pause, a resume and a re-sent selection never switch it. Under the
namespace's sources lease, the switch first queues the retirement of the copies at the
previous home (reason `access_changed`, filed under the namespace for a narrowing and
under the mirror for a widening) and asks for a full turn, then writes the row with the
new access, then drops the replica's copy stamps of the namespace. The entry comes
first: a row write that fails leaves copies retired and sent again to the home they had,
never a narrowing's copies left in the namespace with no entry that withholds them.

- **Narrowing** (`namespace` to `mirrored`) applies at once. While the namespace's entry
  for the source is pending, copy freshness withholds its namespace addresses as past
  every bound (`switched_in`), whatever the source's row says since: removed, or its name
  taken by a newer source. The replica that took the call reads its stamps next with
  sequential consistency, so it withholds them at once, and every other replica within
  the stamp cache's 30 seconds. An entry stays pending while any copy is left. A copy at
  the namespace address of a source whose latest registration, active or not, is
  mirrored answers `knowledge.restore` with `not_restorable`, and so does a copy the
  switch retired once no registration names its source, so no namespace copy of a
  narrowed source is served again. Its preview names who loses reach: a namespace
  source stores no list, so every reader of the namespace does. `losing_reach` holds the
  subjects of the live grants on each place of the namespace's lineage (the namespace,
  and for a collection the collections above it), at most 200 sorted, from one read of
  those grants past every acknowledged write (`collection_readers.grants_on`) that the
  narrowing's `readers` count reads too; a collection above it is listed only where
  `sharing.roles` gives the caller viewer on it, as `grants.list` needs, and
  `losing_reach_truncated` says the cut dropped a subject or a hidden collection grants
  one not listed. `readers`, filled both ways, is the count `collection_readers` gives,
  the one the source's acknowledgement stores, and `decisions`, filled both ways too, the
  decisions mined from the copies that only they support, counted from lineage
  (`decision_moves.dry_run`): `move` those a person confirmed, pinned or edited, `retire`
  the rest. None of them is in the hash. Once a widening is stored the moves run
  ([path changes](decision-lineage.md#path-changes)).
- **Widening** (`mirrored` to `namespace`) shows the copies to every reader of the
  namespace, so the call confirms it with the `preview_sha256` of its preview. The hash
  covers the change (the op, the org, the namespace, the source's name, id and row
  version, and the new access) and the live grants made on the namespace itself, to
  whichever subject, read strongly. Who reads by another path is not in it, though the
  preview's `readers` counts them: a group's members, a grant on a collection the
  namespace sits under, a service account that inherits its creator's grants, a token's
  own claims. A confirm that also changes the items, the selection or `max_documents`
  still matches: those change what is synced, not who reads it, and the assignment
  checks them as any other. It holds no count: the copies the preview counts move with
  ingestion, and a hash that moved with them would refuse a confirm for no change in
  who reads. A call without the hash answers 409 `PRECONDITION_FAILED`,
  `reason: preview_required`; one whose hash no longer matches, because a grant on the
  namespace changed or the row was rewritten, answers `reason: preview_changed`. The
  same domain function (`server/identity/domain/widening.py`) builds the hash for every
  confirmed widening.

No turn starts while the entry at either home is pending (`_retirement_pending` reads
both), so the full turn that follows sends every document to the new home only once the
old copies are gone. A second switch while an entry is pending answers 409
`SOURCE_RETIRING`. A switch waits for every live process to run the build that reads it
(`ACCESS_SWITCH_MIGRATION`; [rolling upgrades](rolling-upgrades.md), rule 576).

## Removal and retirement

A mirrored assignment's copies are retired as every mirrored source's are: its removal
queues the retirement under the mirror, and the retirement worker removes the documents
the source's `source-id:` tag names there. Its entry is cleared only once it is older
than a sync turn's bound, as a namespace assignment's is: each upload is a request of
its own, which the turn's lease does not hold, so one in flight at the removal can land
after the copies are gone and is retired by the next pass. A turn that reports revoked access, observes
a document gone or meets an erasure's keep-out retires the copies at the mirror, under
the turn's lease. The copy age scan reads the copies at the mirror, and the namespace's
erasure erases the mirror with the namespace. Under the Postgres authority the walk of
the assigned sources reads an index built for both accesses
(`132_knowledge_sources_assigned_walk.sql`).

A removal with the documents (`delete_documents`) of any assigned source purges its key
range at both homes, the namespace and its mirror when it has one, live copies and those
deleted inside the restore window alike (`mirrors.assigned_homes`): a switch leaves the
copies at the previous home until its retirement takes them, and restorable there after.
The request purges what its bound allows, and the worker the rest, under the removal's
entry, or under the switch's entry at the previous home, which takes the removal's change
once the source's row is inactive. A narrowed source whose namespace has no mirror yet
queues no removal entry, so the switch's entry is what finishes its namespace copies.

## A person's erasure

A worker's upload carries no turns, so a speaker erasure that includes the namespace's
mirror line changes none of a mirrored assignment's copies: it rewrites the person's
turns in the mirror's other copies. The copies are kept apart for the readers each copy's
list admits, as a mirrored Drive source's files are. The preview names such a source
among what it could not check, with no count, and says so. A worker's later uploads are
stored as sent: an upload is kept out only where an erasure removed the same document of
the namespace whole, read from the namespace's entries under the document's namespace
address, as the exclusion list names it. Removing the source, or erasing the namespace,
removes its copies.

A mirror's access sets hold each access key as its hash, the set id of that key alone, so
a set row names no one and a user erasure has nothing to take from it; a namespace
erasure deletes the mirror's sets (`vector_access_sets.delete`).

## What a namespace admin is shown

`knowledge.source.list` and `knowledge.source.inspect` answer a namespace admin three
counts of each assigned source: `access_stale`, its copies whose list is past the
source's bound now, counted in the mirror on a request marked as reading it, left out
when they could not be counted and 0 for a namespace source; `access_missing`, the
documents its last turn could not store for want of a usable list, those whose list its
worker found past the source's lag (`acl_stale`) among them; and `withheld_n1`, those its
worker kept back because the server stored no lists. Any other caller is answered none of
the three keys and costs no statement.

The counts can name one document twice. A document whose new list is missing or too old
keeps its copy, with the list stored before, and once that list passes the bound the copy
is in `access_stale` as well. The worker ages a list on the same bound, so a row it found
past it whose copy exists is in both counts at once. The worker's turn count `acl_stale`
counts the upstream documents it sent nothing of. The withheld reason of the same name
counts copies: in an answer's coverage, the stored copies a reader was not shown for
their list's age, and in `loom.knowledge.access.withheld`, the uploads that came with a
list already past the bound.

A read of a mirror is private work, so no read path counts a stale list in a shared
metric. The `LoomAccessListStale` alert reads two counters kept outside it instead. The
copy age scan counts, per namespace of its page with a mirrored source, the sources not
paused that hold a copy whose list is past the bound (one read of the mirror and one
`count_stale_lists`), and its pass adds them to `loom.knowledge.access.stale_sources` once
it leaves its private scope: that catches lists that age with no upload. An upload sent
with a list already past the bound is counted `acl_stale` by
`loom.knowledge.access.withheld`.

## What a reader of the namespace is shown

`knowledge.source.list` and `knowledge.source.inspect` show every reader of the
namespace a mirrored assignment's schedule (its status, when it last synced and was
verified, when its next turn is due, when its copies are withheld and deleted) and none
of its counts: no documents seen, changed, removed or refused, no copies held back, no
reader counts and no held puts, since each describes documents only some readers may
know of. A native mirrored source's counts are shown to none either.

## Explaining access

`knowledge.access.explain` answers whether one person can read one item of a namespace
now, and why, as reason codes only: `{reads, codes}`. It never names a title, a text, a
source, a group or a count, writes nothing, and its ledger row keeps neither the item nor
the person.

The item is the namespace's own document at the address and each copy the namespace's
mirrored and observed sources keep of it, of any source kind. The person is an email or a
sign-in subject. Email, domain and group entries match the verified emails and hosted domain of
the one account the address ties to. The owner entry matches the canonical subject, which
for an address no account ties to is the address itself. An address that ties to more than
one account names no one person, so it is answered `identity_ambiguous` alone.

`reads` is true when the person reads the namespace and either the namespace holds the
document and reads serve it, or a copy's list admits the person within its source's bound,
judged by the rule a read applies. The person reads the namespace as the gate would admit
a sign-in of theirs, from what is stored, never from a token's claim:

- a grant: their own on the namespace, on a shared collection also a group's or
  everyone's, there or on a collection above it; or the namespace is their personal one.
  On a restricted namespace only a grant held directly counts, never the one a service
  account reads through its creator;
- else their org admin row in the org, for a namespace that is not restricted, a repository
  or a shared collection.

The deployment's platform admin list gives no role in an org, so it admits nobody here. An
operator's platform grants are the org's to list (`org.platform_grants`), not explained
here.

While restricted reads are switched off (`LOOM_RESTRICTED_SERVE=false`), a restricted
namespace admits nobody. Two reads the gate allows are not counted, so the answer is
`no_namespace_grant` for a person only they admit: a role that an identity provider's group
gives at sign-in, which is stored nowhere, and a read of a configured repository the
deployment opens to the whole org, which needs no grant. A copy a worker keeps for its
owner admits its owner alone, as a read admits it. A source's own authority, such as a
crawl's delegation or a connection, is not checked again.

An item that every read leaves out is `copy_withheld` and admits nobody: the copy of a
source assigned to a worker whose connection nobody verified within the bound, one a
switch to `access: mirrored` left in the namespace while its retirement waits
([copies of a connection nobody verified](document-sources.md#copies-of-a-connection-nobody-verified)),
a document of a source set to withhold whose deletion clock is past its bound
([a source past its deletion bound](document-sources.md#a-source-past-its-deletion-bound)),
a copy or a document of a source read by its whole collection past the deadline of an
acknowledgement or an `upstream_rights` declaration it lacks
([a source past its acknowledgement deadline](document-sources.md#a-source-past-its-acknowledgement-deadline)),
any mirrored copy while sign-in is off, or a connected or crawl source's copy while
`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is off, as a read leaves it out whatever its
list and the source's own authority say
([access follows the source](document-sources.md#access-follows-the-source)).
Each is judged at the namespace and address that store it, as a read judges it: a copy
against the stamps a read compares, a source's document by the tags its stored rows carry.
A mirror holds no stamp and no such withhold, so a mirrored copy is judged by its own list
alone.

A namespace admin explains the items of the namespace's shared sources, the ones no person
owns. Which sources the caller may explain is decided from the registry before any document
row is read, so an item of a personal source costs a namespace admin the same reads, and
gets the same answer, as an item that does not exist: `item_not_found`.

Since the admin may name any address, an answer tells them some facts beyond the
access decision:

- that the item exists, by any code but `item_not_found`;
- whether the address ties to more than one account (`identity_ambiguous`) and, with a
  copy held, whether the person has a verified email (`no_verified_email`);
- whether the person is an org admin, when no grant admits them (`org_admin`);
- whether a group a copy's list names holds the person (`listed_group`,
  `membership_stale`, `group_cap_exceeded`, `group_cap_unknown`), never which group;
- whether reads withhold the item (`copy_withheld`), whoever the person is: its source's
  state, which `knowledge.source.list` shows a viewer of an assigned source, and the
  catalogue a reader of a source set to withhold, as its deletion clock.

| Code                                | Meaning                                                                                                                                                                                                                                                           |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `item_not_found`                    | No such item in the namespace, or one the caller may not explain                                                                                                                                                                                                  |
| `namespace_grant`                   | A grant gives the person viewer on the namespace, or it is their own                                                                                                                                                                                              |
| `org_admin`                         | No grant, but the person is an org admin, who reads this namespace                                                                                                                                                                                                |
| `no_namespace_grant`                | Neither a grant nor an admin role gives the person viewer on the namespace                                                                                                                                                                                        |
| `not_a_person`                      | A bot, an agent or a group: only a list open to anyone admits it                                                                                                                                                                                                  |
| `identity_ambiguous`                | The address ties to more than one account, so nothing is judged for it                                                                                                                                                                                            |
| `no_verified_email`                 | The person has no verified email, so no email, domain or group entry matches                                                                                                                                                                                      |
| `copy_withheld`                     | Reads leave the item out: its source went unverified, switched to mirrored access, is set to withhold past its deletion bound, is past the deadline of an acknowledgement or `upstream_rights` declaration it lacks, or is a mirrored copy the deployment stopped |
| `list_unread`                       | The copy has no current access list: nobody reads it                                                                                                                                                                                                              |
| `list_stale`                        | The copy's list, or its source's listing, is older than the source's bound                                                                                                                                                                                        |
| `not_presenting`                    | An observed copy: the person does not present to its source                                                                                                                                                                                                       |
| `listing_in_progress`               | An observed copy: the person's first complete listing has not ended yet                                                                                                                                                                                           |
| `listing_stale`                     | An observed copy: the person's last complete listing is older than the source's bound, or failed                                                                                                                                                                  |
| `single_presenter_not_opted_in`     | No copy is stored: only the person's own listing holds the item, and they did not opt in                                                                                                                                                                          |
| `anyone`                            | The list admits anyone                                                                                                                                                                                                                                            |
| `listed_owner`                      | The person owns the copy                                                                                                                                                                                                                                          |
| `listed_email`                      | A verified email of the person is on the list                                                                                                                                                                                                                     |
| `listed_domain`                     | The person's verified domain is on the list                                                                                                                                                                                                                       |
| `listed_group`                      | The person is in a listed group whose membership was read within the bound                                                                                                                                                                                        |
| `membership_stale`                  | A listed group holds the person, but its membership was read past the bound                                                                                                                                                                                       |
| `group_cap_exceeded`                | A listed group holds the person, but they are in more of the source's groups than allowed                                                                                                                                                                         |
| `group_cap_unknown`                 | A listed group holds the person, but the source's over-cap count is not known for them                                                                                                                                                                            |
| `not_listed`                        | No entry of the list names the person, or the copy is a worker's for its owner alone                                                                                                                                                                              |
| `not_discoverable`                  | The list admits the person, but search and listing leave the copy out for them                                                                                                                                                                                    |
| `audience_no_namespace_grant`       | With `audience`: no grant gives the group viewer on the namespace, so a read under it is cut from the namespace                                                                                                                                                   |
| `audience_unbound`                  | With `audience`: no binding of the copy's source names the bot and that group                                                                                                                                                                                     |
| `audience_too_large`                | The group resolves to more members than `LOOM_KNOWLEDGE_AUDIENCE_ADMISSION_MAX_MEMBERS`                                                                                                                                                                           |
| `audience_too_small`                | The group resolves to fewer members than `LOOM_KNOWLEDGE_AUDIENCE_ADMISSION_MIN_MEMBERS`                                                                                                                                                                          |
| `audience_stale`                    | The group's membership was not read within the source's bound                                                                                                                                                                                                     |
| `conversation_unverified`           | A binding's conversation has no member list synced within the bound that identifies every member, and the binding is not host-enforced                                                                                                                            |
| `conversation_member_outside_group` | A binding's conversation's synced member list holds someone outside the group                                                                                                                                                                                     |
| `accountable_person_inactive`       | A binding's accountable person is not an active person of the org                                                                                                                                                                                                 |
| `audience_member_not_listed`        | The copy's list leaves out a member of the group, or a member does not present it                                                                                                                                                                                 |
| `accountable_person_not_listed`     | The copy's list leaves out a binding's accountable person, or they do not present it                                                                                                                                                                              |

`not_discoverable` follows the rule of [who discovers a copy](#who-discovers-a-copy): the
copy is org-wide or link-shared, its source does not set `discover_org_wide`, and the
list's owner, email and group entries do not name the person. `reads` is unchanged by it,
since a fetch by the copy's address serves it.

An observed source's copy is judged as a read judges it, by the person's own presenter
row and the presenter set the copy's list names: `not_presenting` when they do not
present to the source, `listing_in_progress` while their first complete listing has not
ended or waits for the source's listing budget, `listing_stale` when their last complete
listing ended past the bound (or failed with none within it), and `not_listed` when their
listing is fresh and the set leaves them out. An admitted observed copy adds no code. When
the source stores no copy because the person's current listing alone holds the item and
they did not opt in to storing what only they can open, the answer is
`single_presenter_not_opted_in`, not `item_not_found`. To tell whether one presenter's
listing alone holds the item, explain reads the source's presenter rows and their current
listings of the item, only once the principal names a person, and answers only for that
person: it never says who else lists an item.

With `audience` (`group:<id>`) the principal is a bot (`sa:<bot>`), and each copy is
judged as the bot's read under that group audience admits it
([per-item content under an audience bound to a bot](security.md#per-item-content-under-an-audience-bound-to-a-bot)):
the copy's source's bindings of that bot and group, each holding, then the copy's own list
as for any read, then whether it admits every member of the group and every accountable
person. A read under the group is cut to the namespaces the group reads, so a group with
no grant on the namespace reads nothing there whatever the bot's own grant
(`audience_no_namespace_grant`, beside the bot's own grant code). A binding condition that
fails gives its code (`audience_unbound` to
`accountable_person_inactive`), a list that leaves out a member
`audience_member_not_listed`, and one that leaves out an accountable person
`accountable_person_not_listed`. No code names the member or person, and the answer holds
nothing of another person's list. An audience that is not a group answers 422
`audience_not_group`, and a principal that is not a bot `principal_not_bot`.

Each code appears once, in the table's order. A grant, admin role, list, membership,
directory row, copy stamp, registration or clocks row of a source a card withholds, or a
document's tags that cannot be read answers 503 `BACKEND_UNAVAILABLE` and no code. So
does a withhold card read that fails while the process holds no last good answer for the
namespace, which it keeps for up to 600 s; with one, explain answers from it, as a read
does. A failed grant read is never `no_namespace_grant`, and an unread stamp, card,
registration, clock or tags read is never `copy_withheld`, though a read leaves the item
out while they are unread. A namespace that holds more assigned sources or switches than
one stamp read returns
([unverified copies](document-sources.md#copies-of-a-connection-nobody-verified)) has its
stamps unread on every request, so an explain of a copy address there refuses until it
holds fewer.

## Memory readers

A memory may name principal ids in `readers` on `memory.set` and `memory.bulk_set`.
The list is stored on the memory row, on each later version, and on the embedding
row a search reads. Left out, a later version keeps the stored list. Empty, or never set, the row keeps today's reach: the
user it is filed under, or the whole namespace when that user is the shared one. A
non-empty list replaces that reach. `memory.search`, `memory.get`, `memory.list` and
`memory.ask` serve the row only to a caller the list names. A row they hold back is
counted in `coverage.withheld` under `readers`, and the answer does not contain its
text or its key. A search that names a user also returns open rows filed under the
shared user, in that same query. On a server that requires a token, the caller is the token's subject,
the user id that subject names, and its agent id. Loom Lite, and a server that does
not require a token, uses the `user_id` the call declares.

`memory.grant` adds a principal and `memory.revoke` removes one, by `memory_key` or by
`tag`. Each call writes an audit row that names the key or the tag and the principal,
and reports `updated`, `skipped` and `denied`. The memory's value does not change. A
revoke is visible on the next read. A grant by tag leaves an open row unchanged and
counts it in `skipped`, because the principal can already read it. Passing `narrow`,
or granting by `memory_key`, starts the reader list: the row's user stays on it, or
one caller id when that user is the shared one. A revoke on an open row records the
principal on `denied` and counts the row in `denied`. A later grant of that principal
clears the entry and leaves the row open. A row that already names readers changes
only that list, and a deny does not override it. Revoking the last reader stores an
empty list, which restores today's reach except for principals still named in `denied`.
On a non-empty list, a caller the list names may change it, and so may the row's user,
and the shared identity on a row filed under it. A caller none of those admit gets
the answer for a missing key.

`memory.set` and `memory.bulk_set` answer 422 `UNKNOWN_ARGUMENT` for an unknown field,
including an unknown key on a bulk entry, and store nothing. The retired field
`await_verdict` is still ignored and named in `ignored_args`. `memory.pin` still
reports an unknown field and applies the rest of the call.

A write that stores a non-empty reader list, or a non-empty deny list, waits until
every live server has that column, and otherwise answers 503 `rollout_incomplete`. A
server that does not read the column serves the row to every caller its user admits.
