# Source contract

A source's contract says what its reader can prove about the upstream, what the
upstream's terms let Loom keep, which read mode follows from both and an admin's choice,
and how stale each of its four clocks may get. This page covers the capability words and
how a qualification report proves them, the terms, the mode ladder and its step-down
rule, an admin's choice and the contract view every answer shows, the quality tiers, the
four clocks, the words each native kind declares and how a kind's listing is proven per
person.

The contract is pure code with no I/O and no settings: a caller passes the bounds it
reads. `loom knowledge source worker-capabilities` prints its eight worker words in
contract order. No path serves by mode, so a source reads as its kind and its settings
decide. List, inspect and the catalogue show each source's mode, from the words its spec
declares, those a qualification proved ([qualification](#qualification)) and an admin's
choice ([the admin's choice](#the-admins-choice)), and the catalogue its clocks
([clocks on a card](#clocks-on-a-card)).

## Capability words

A reader declares the words it holds for each data set (a channel, a repository, a
table). A word holds when the reader does what the table says, and only a qualification
report proves it ([proof](#proof)).

| Word                   | Held when the reader                                                                        |
| ---------------------- | ------------------------------------------------------------------------------------------- |
| `listing`              | enumerates the data set's items page by page, and a cursor resumes after the last page read |
| `search`               | has the upstream answer a query over the data set                                           |
| `revisions`            | reads a revision on each item, so an unchanged item is not read again                       |
| `removal_evidence`     | reads the upstream's report that an item was removed, so a copy is retired on proof         |
| `subscriptions`        | receives the upstream's change notices for the data set                                     |
| `list_changes`         | lists what changed since a cursor, so a turn reads only the changes                         |
| `complete_enumeration` | lists everything its credential can read, so an item missing from a full listing is gone    |
| `document_permissions` | reads who may see each item, so each copy carries its access list                           |
| `identities`           | resolves the upstream's user ids to people, so an access list names principals Loom knows   |
| `service_auth`         | reads with a service credential no person owns                                              |
| `live_ops`             | answers a governed read at request time                                                     |
| `relations`            | reports typed links between items                                                           |
| `facets`               | reports typed field values on items                                                         |
| `person_listing`       | lists, under each person's own credential, only what that person may open                   |

The first eight are the words the worker's capability read answers, in the same order
(`WORKER_WORDS`); the [worker boundary](mcp-source-worker-boundary.md#what-a-server-supports)
has the rule for each of them.

### Proof

A word is proven only by a qualification report run against the source's current spec
digest. A declared word with no such report proves nothing, so a mode never rises on a
claim nobody checked. A stored report has:

| Field         | Holds                                                                       |
| ------------- | --------------------------------------------------------------------------- |
| `spec_digest` | the digest of the spec the report ran against: 64 lowercase hex characters  |
| `stage`       | `offline`, `live`, or `release` for a native kind proven in CI              |
| `api_version` | the upstream API version the report ran against                             |
| `results`     | at most 64 results, each a `word`, an `outcome`, a `reason` and a `fixture` |
| `ran_at`      | when the report ran, with its time zone                                     |

An outcome is `proven`, `failed` or `not_claimed`, and each text holds at most 200
characters. A proven `person_listing` result also holds `enumeration_complete`. A report
with a missing or mistyped field, an unknown word, stage or outcome, an
`enumeration_complete` that is not a boolean, a naive time or too many results does not
parse, and the source reads as having an unreadable report. A key the parser does not
know is ignored.

Each word then has a state: declared, proven, when it was proven, and a reason. A
proven `person_listing` also says whether enumeration is complete: only when every one
of its results says so, so a result without the flag reads as incomplete.

| Reason             | When                                                                     |
| ------------------ | ------------------------------------------------------------------------ |
| empty              | proven, or not declared                                                  |
| `no_report`        | the source has no report                                                 |
| `unreadable`       | the stored report does not parse                                         |
| `other_digest`     | the report ran against another spec digest, or the source has no digest  |
| `not_claimed`      | the report has no result for the word, or a result that is `not_claimed` |
| `failed:<rule>`    | a result for the word failed, naming the rule it broke                   |
| `partial`          | proven, and the kind holds the word in part (`PARTIAL_WORDS`)            |
| `live_pending`     | the report for the current digest ran offline only                       |
| `no_release_proof` | a native kind declares the word and its release does not prove it        |

A word with several results is proven only when every one of them is `proven`, and any
`failed` result fails it. A namespace admin sees each word's reason on the card; any
other reader sees whether it is declared and proven, with no reason. Every reader sees
whether a proven `person_listing` is enumeration complete: it is a fact of the proof,
not a detail of the report.

## Qualification

A qualification runs the conformance harness of the source worker
(`source_worker/loom_source_worker/conformance/`) over a spec: a worker's reader profile
or [read mapping](source-mapping.md#version-2), or a native kind's adapter in CI. The
spec claims its words in a `conformance` block and names the fixtures they are judged
on, recorded from the upstream once before and once after a few seeded changes (epochs
`e0` and `e1`). Each claimed word runs its criterion on a fresh reader over one epoch of
the recording, through a fake upstream that answers only what was recorded: a request
the fixtures do not hold fails the word `fixture_miss`.

| Word                   | Holds when, on the fixtures                                                                                                                                                                                                                | Live check                                                       |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------- |
| `listing`              | a walk of `e0` reads at least two pages, the first with a checkpoint; ids are unique, the same on a second walk, and are the recorded set                                                                                                  | two pages, twice: unique rows, the unchanged ones in one order   |
| `list_changes`         | from the last checkpoint of a walk of `e0`, the changed-since listing of `e1` names the edits, the one at the newest second included, and nothing unchanged                                                                                | none                                                             |
| `revisions`            | an unchanged document keeps its revision across the epochs, and the edited one gets another                                                                                                                                                | none                                                             |
| `removal_evidence`     | the deleted document reads `gone` in `e1`, and under each transient fault no present document does                                                                                                                                         | a lookup of a document listed now answers, and not `gone`        |
| `complete_enumeration` | a walk of `e0` ends on a complete page naming the recorded set, and a walk whose second call fails ends on none                                                                                                                            | none                                                             |
| `document_permissions` | each recorded grant arrives as the fetched document's access list                                                                                                                                                                          | none                                                             |
| `identities`           | the identity reader lists the recorded users, groups and memberships, each member by its verified email                                                                                                                                    | every member is a listed user's verified email                   |
| `service_auth`         | the credential is a service's and every granted scope reads as read-only                                                                                                                                                                   | the live checks ran on that credential, with no person's session |
| `live_ops`             | each recorded op's binding is read-only, its golden run ends within its deadline and its result validates against its schema                                                                                                               | the golden runs, against the upstream                            |
| `relations`            | each document the recording names links for, fetched in `e0`, states exactly its recorded links, each a declared relation to a recorded id or an https link; fetched in `e1`, the edited document no longer states a link its edit removed | none                                                             |
| `facets`               | each document the recording names values for, fetched in `e0`, gives exactly its recorded values by field, each a well-formed field and value; fetched in `e1`, the edited document's values changed                                       | none                                                             |
| `person_listing`       | each person's own recording, judged against the manifest's ground truth by the three probes ([in a qualification](#in-a-qualification))                                                                                                    | none                                                             |

A transient failure is never evidence of a removal: `removal_evidence` injects a server
error, a rate limit, a timeout and a refusal on the fetch, on the lookup and on a
listing's second call, and any of them read as `gone` fails the word
`transient_gone:<fault>`. A fault on the fetch or the lookup fails each call that names
the document: in a segment of its path, a query value or its body over HTTP, or in a
tool call's arguments. Live, a lookup the reader raises on, such as a rate limit,
proves nothing either: the word fails `live:reader:<code>`. A claimed word with no
criterion (`search`, `subscriptions`) fails `no_criterion`, so no claim lifts a mode
unchecked. A criterion that raises fails its own word alone (`harness_error`), a word
the recording holds no evidence for fails `no_fixtures`, and a walk of the recording
that passes 10,512 pages, one for each file a recording may hold and one for each id
its manifest may name, fails `too_many_pages`, so a reader whose cursors cycle through
the recorded answers ends before the deadline.

**Cursor steps.** Once its walk holds, `listing` checks how a reader resumes, and
`list_changes`, once the changed-since listing holds, how the cursor moves:

| Step              | Holds when                                                                                                                                                                                                                                                                                                                                                                                         | Fails with                                                              |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| checkpoint replay | a fresh reader resumed from the checkpoint of the first, the middle and the last page with pages after it lists exactly the documents of the pages after it, in order                                                                                                                                                                                                                              | `checkpoint_replay`                                                     |
| expired cursor    | over the epoch the manifest names `expired_epoch`, whose first call answers that the cursor expired, a reader resumed from the first page's checkpoint starts its listing over rather than raise: it ends no page complete before it listed the recorded set, and reports no recorded document gone                                                                                                | `expired_cursor`                                                        |
| future cursor     | with `future_item` modified a day past the recording's `clock`, the changed-since listing still names the edit: the checkpoint stays at or before the clock                                                                                                                                                                                                                                        | `future_cursor`                                                         |
| concurrent writes | the first page listed from one epoch and the rest, resumed at its checkpoint, from one that holds inserts, edits and deletes made in between: each document both epochs hold is listed once, each insert and edit by the rest or the changes after it, and nothing the second epoch holds is reported gone, though a deleted document or a tombstone may be                                        | `resume_skipped`, `resume_repeated`, `concurrent_missed`, `resume_gone` |
| watermark         | with `watermark` set, sync turns over the recording against a Loom held in memory: when every put of the second page's last document fails for a turn, the stored cursor stays at the first page's checkpoint, so the next turn resumes at the second page and holds every recorded document; a changed-since turn over `e1` then puts `boundary_edited`, the document edited at the newest second | `watermark`, `skew`                                                     |

The expired-cursor step runs on fixtures that name the epoch, which a spec records once
its reader declares how its upstream says a cursor expired. The concurrent-writes step
needs the manifest's `ids` and a first page with more after it, and fails `no_fixtures`
without them. The watermark step runs when the manifest sets `watermark`, which needs
`ids` and `boundary_edited`. Its turns fetch each document they list, so its fixtures
hold a fetch of every document of `e0` and of each change in `e1`, more than the one
fetch an epoch that `record_mapped.py` records. On a recording of one page it runs its
turns with no failed put. It reads through the sync engine, which the harness does not
import, so the turn's qualification and the `qualify` command hand it to the harness
(`watermark.STEPS`).

**Fuzzing.** The worker's tests drive each reference reader (`mapped`, `sitemap`,
`table`) through a model upstream with Hypothesis
(`source_worker/tests/test_conformance_fuzz.py`): creates, edits, deletes and reorders,
an upstream clock up to two minutes ahead of the reader's or behind it, sync turns
against a Loom held in memory, and a transient fault on one turn's listing, fetches or
removal lookups. After every turn no copy is retired whose document the upstream held,
each stored cursor ends a page the reader listed and stands after only documents the
turn stored or failed to fetch, and an absence check runs only after a listing that
named every document. Once the upstream is quiet and its clock the reader's, a few turns
hold exactly its documents at their revisions.

**The MCP conformance suite.** `loom-source-sync qualify --mcp-conformance DIR --url
URL` runs the published MCP conformance suite against an MCP server before a mapping
reads it: the read-only scenarios `server-initialize` and `tools-list`, judged at the
protocol revision the worker's MCP client asks for, `2025-11-25`. The suite is pinned
with its lockfile in `source_worker/conformance-suite/` and runs on node 22. It never
holds the credential: it talks to a relay on a loopback address (`mcp_relay.py`), at a
random path that only the suite's command line names, which adds the bearer token
`--credential-file` holds and sends on only `initialize`, `notifications/initialized`,
`ping`, `tools/list` and the session's GET and DELETE, by the outbound rules of the
worker's MCP client: a public address resolved at each request, only the protocol's own
headers, no redirect followed and no proxy setting read. Every other request is answered
`-32601`, so no scenario calls a tool that could write, and a message is sent on as the
relay parsed it, with an `Mcp-Method` header that names its method. The relay refuses a
request whose `Host` is not its own address or that carries an `Origin`, so a browser
page cannot reach it, and answers 404 on any other path, so a local process that cannot
read the suite's command line cannot use the token. The command prints the check
`mcp_conformance`: `passed`, `failed` with `exit_<code>` or `timeout`, or `not_run` with
`node_missing`, `suite_missing` or `not_started`. With `--json` it keeps what the suite
printed, which names the scenario that failed, in a file only its owner may read and
names its path as `output`; it never logs it. It proves no word. CI runs the whole suite
against the model upstream the worker's tests use, with a baseline of the scenarios the
model does not serve (`source_worker/tests/fixtures/mcp_suite_baseline.yml`): a scenario
that fails and is not listed fails the job, and so does a listed one that passes.

The live `listing` check reads an upstream that may be written while it runs: during or
between the two walks a row may enter or leave the two pages, or be listed again at a
new revision or time, as an edit moves a row to the head of a listing newest first. So a
walk fails `duplicate_id` only for a row it lists twice unchanged, and the word fails
`unstable_ids` only when the rows each walk lists once, unchanged between the walks,
come in another order.

**The digest binding.** The `conformance` block sits inside the spec and pins its
fixtures by `fixtures_sha256`: the SHA-256 over the sorted lines
`<relative path>\t<SHA-256 of the file>`. So one changed fixture byte changes the spec's
digest, and every report the old bytes proved stops applying. A fixtures directory that
holds a symlink, is over its bounds or does not match its pin fails every claimed word
`fixtures_<rule>`.

**A worker source.** A claim from a server that lists `contract_v2` in its
`server_features` names `qualify` on the turn while no report is stored for the assigned
profile's digest (`first`), or while the stored one failed a word on what a later run
may not meet (`retry`): a live check, which read the upstream as it was then, a reader's
error, a deadline, fixtures as the worker found them mounted, or a harness that could
not run. A criterion's verdict on the recording is not retried: only the nightly run of
a live report reads it again. Once a turn reported on the digest, stored or not, no turn
is asked again for a day, and once two stored reports in a row ran out of time
(`deadline` or a reader's `timeout`, offline or live), `first` and `retry` stop until
the digest changes: a reader that waits longer between requests than the run's bound
allows would spend that bound of a turn every day. The worker runs the harness on the
bound profile, its fixtures and then the upstream, before the listing; each call of a
live check is a step of the turn's upstream share, and a rate limit the upstream
answers, a stop or a lost claim ends the turn as at any step, with no further live call.
The turn's last commit carries the report, and the server stores it in the source's sync
state when its `spec_digest` is the assigned digest, in place of the one before. The
card reads the stored report fail closed:

- no report, or one that does not parse, proves nothing;
- a report for another digest proves none of its words (`other_digest`);
- an offline report proves none (`live_pending`);
- a `document_permissions` pass is stored as the [leak probe](#the-leak-probe) of the
  turn judged it, and as failed, `leak_probe_pending`, when no probe ran, since the
  worker alone never proves who may read a copy. A commit whose report names a reason
  that starts with `leak_probe` is refused: those reasons are the probe's alone.

A worker of the release before reads no `qualify` and sends no report, so the source's
words stay unproven until the worker is upgraded. A worker sends a `person_listing`
result only to a server that lists `person_listing` in its claim's `server_features`,
which a server does once every live process runs the build that reads such a report
([rolling upgrades](rolling-upgrades.md#the-rules)); to any other server the report
leaves that result out. A report stored without it keeps the word undeclared, and
`conformance.qualify_due` asks for no other on that account, so a source qualified
before every process ran that build shows `person_listing` only once it is qualified
again (`loom knowledge source sync-now --qualify`, or **Qualify** in its Contract
section).

**Qualification turns.** Two more reasons name `qualify` on a claim. `request`: a
namespace admin asked with `knowledge.source.sync_now` and `qualify: true`, and no turn
claimed since has reported on the digest. A turn claimed before the request started
without it, so its report leaves the request to the next turn. The claim and the last
commit both date a turn from when it took the source's turn lease, so they agree on
which request it ran. A request comes before every other rule, the day's wait and the
stop after two timed-out runs included. `nightly`: the stored report ran live and the
last turn reported on the digest a day ago or more, so a word the upstream stops meeting
is found within a day. The nightly run outlives the stop after two timed-out runs while
the digest holds a word proven live (`qualify_proven`): a timed-out run cannot judge the
word, so it stays among those words, and the next night reads it again. A digest that
holds none is not asked again. A qualification turn is an ordinary turn: the worker runs
the harness, then lists, so no source loses a turn to it. The request waits in the
source's sync state as `qualify_requested_at`, and the contract view shows it to a
namespace admin until a turn claimed after it reports, whose last commit removes it. A
worker that runs no qualification turns leaves it there until it is upgraded. `sync_now`
with `qualify` also asks for a turn, as a plain `sync_now` does, so the worker's next
claim runs it. It refuses a source no worker is assigned (`qualify_not_applicable`: a
native kind's release proves its words), a call that also sends `full` or
`accept_absent` (`qualify_alone`), and a paused source.

**A native kind.** A native kind runs no turn of its own, so its release proves its
words: CI runs the same harness over each kind's recorded client fixtures
(`tests/integration/native_conformance.py`), and `NATIVE_PROVEN`
(`server/knowledge/domain/native_proof.py`) lists the words that run proves. The card
shows them proven with no run time, and every other declared word unproven,
`no_release_proof`. [Release proof](#release-proof) lists what each kind proves. A
kind's spec digest is the SHA-256 of its declared and proven words, so a release that
changes either is another spec.

Each stored report adds one to the counter `loom.source.qualification` a word, by stage,
word and outcome ([telemetry](../features/observability/telemetry.md)).

### The leak probe

The harness checks that a reader carries each recorded grant, not that Loom serves a
copy only to the readers its list admits. The leak probe checks the second through the
read path a search takes (`source_access.probe_plan`, then `ReadPlan.check`), never
through the list check alone. A claim lists the worker's `features`; for a mirrored
source whose worker lists `qualify_canary`, a qualification turn's `qualify` names a
`canary`: a document id, a member's email and a group, from one random nonce. The email
is at the reserved `.invalid` domain and the group is a random name no group directory
maps, so no reader holds either. The worker puts that document after the harness and
before the listing, its access list naming the member and the group, keeps its id out of
the listing's absence check, and says on the turn's last commit whether the put was
stored (`canary_put`). The probe takes none of the source's room: the put stores it at
the cap, and the source's own documents are counted without it. A server of the release
before counts it, so at the cap it answers the probe's put `over_cap`; the worker reads
that as a put a later turn may store, as one that was paced or over the namespace's
model budget (`over_budget`), and its last commit carries no report. When that commit's
report passes `document_permissions` under the digest the turn qualifies, the assigned
one or a revision's ([revisions](#revisions)), the server reads the copy as three
readers:

| Case         | Reader                                      | Served |
| ------------ | ------------------------------------------- | ------ |
| `non_member` | a reader on no list, of the member's domain | no     |
| `unmapped`   | a reader named like the probe group         | no     |
| `member`     | the member                                  | yes    |

Then it judges the member's copy one second past the source's bound on a list's age,
which must not be served (`stale_served`). Each answer as the table says proves the
word. The first case that answers otherwise fails it `leak_probe:<case>`, as does a copy
the mirror does not hold (`not_stored`), a copy outside a mirror (`namespace_wide`), a
read that bound no source, held no bound for it or failed, a read of the probe's own
that raised included (`unread`), since its refusals prove nothing, or a commit without
`canary_put` (`not_put`). The probe replaces only the worker's pass: a word the worker
failed stays failed. The server retires the copy once the commit's state write lands, so
a last commit sent again after a failure reads the same copy. That write keeps the copy
named in `qualify_turn`, and the source's next claim retires it again and drops the
entry, so a retirement that fails, or a replica that stops before it runs, leaves no
copy behind; a turn that ends with no last commit has its copy retired at that claim
too. A claim whose retirement of the copy fails, or is kept back by holds that cannot
be read or by a hold placed since the read, writes nothing, so the entry stays for the
next claim. A retirement that fails refuses the claim. Holds that cannot be read, or a
hold placed since the read, skip only that source, which a claim that starts no turn
names in `attention` as `blocked` with `holds_unreadable`, and the worker's other
sources go on. A probe that fails logs `source leak probe failed` with its case, under
the query tag `source_leak_probe`.

The claim records the canary in the sync state (`qualify_turn`), one write under the
namespace's sources lease. A spec that runs no qualification sends no report, so while
the digest has no stored report, two turns in a row that named a canary and ended with
no report stop the claims naming one (`qualify_unreported`); the second turn retries a
put that was paced, not answered, over the model budget or kept out at the cap. Once the
digest has a stored report, claims name one again, and a namespace admin's request
clears the count, so the turns it asks name one for up to two more turns. A stored
report that claims no word counts as none here and for the schedule (`qualify_due`), as
the one an approved revision with no `conformance` block holds: its turns send no report
either.

A claim answered `none` lists, among its attention, each mirrored source whose
`document_permissions` the probe failed, or that no probe has proven while the worker
lists no `qualify_canary`, as `qualification_required`. A push source is never among
them: its owner sends each access list, and no probe reads one. A probe that read
nothing is no failure here: the next run reads again. Its turns go on, each copy read
through its own access list.

### Requalify

A stored report that no longer proves a word an earlier live run under the same digest
proved sets `requalify` in the source's sync state: the digest, the words owed, when and
the run's reason. A run that could not judge a word says nothing of the upstream: a
report that holds no result for it, as a worker leaves out `person_listing` for a claim
that does not list the word, a reader's transient error, the upstream's rate limit, timeout or outage
(`reader:rate_limited`, `reader:timeout`, `reader:upstream_unavailable`, each also under
`live:`), a credential the upstream no longer takes (`reader:reconnect_required`,
`reader:access_revoked`, each also under `live:`), which the turn's own status asks a
person to fix, the run's deadline (`deadline`, `live:deadline`), a harness that could
not run (`harness_error`, `live:harness_error`), fixtures it could not read
(`fixtures_<rule>`), and a `document_permissions` pass no probe judged: a probe that
read nothing (`unread`), or none that ran (`leak_probe_pending`), as for a source whose
access was widened to the namespace or a turn whose claim an older build answered. It
stores the word unproven and owes nothing for it, but the earlier proof stands
(`qualify_proven`), so a later run whose verdict fails the word owes it: a live check's
`live:<rule>`, a criterion's rule, a probe's case, or any other reader error: the
upstream's answer, such as `reader:protocol`, `live:reader:mapping_changed` or
`live:reader:denied`, or a tool a person turned off or did not allow (`server_off`,
`tool_not_allowed`). A later report keeps `requalify`, adding any word it lost too,
until one proves every owed word, which clears it; a report of another digest owes
nothing. A source read namespace-wide owes no `document_permissions`, even after a probe
failed it while the source was mirrored: no probe judges a copy read namespace-wide, so
no run could clear it. `qualified` reads the newest report, so a lost word is unproven
at once and the mode it held drops with it. A change logs `source requalify failed` with
the words at warning, and `source requalify passed` at info once it clears.

The contract view shows a namespace admin `requalify` on the stored report. The
catalogue leg copies it into a `contract` row of `loom.knowledge_source_stats` for each
source a worker is assigned, rewritten on a change and daily while it is set. From that
row `ops.incidents` names the source as a `source_contract` incident with the reason
`requalify_failed` and the words, and the census gauge `loom.source.requalify_sources`
counts the sources whose newest row has it set, which
[`LoomSourceRequalifyFailed`](../operations/alerts.md#loomsourcerequalifyfailed) alerts on.

### The link pattern

A spec may declare a `link_pattern`: a link with one `{id}` that names the upstream
document a pasted link points at, under the rules of
[ids, links and moves](source-mapping.md#ids-links-and-moves). A read mapping holds it as
a key of the mapping, a reader profile as a key beside `reader` and `origin` that the
reader's configuration never sees; either way the spec's digest covers it. The harness
checks it on the recorded fixtures with the words, in either stage
(`criteria.link_pattern`): it walks the listing of `e0` and fetches each listed
document, at most 1,000, and each fetched document that carries a link must resolve
through the pattern to its own id.

| Outcome | Reason                                        | Names                                     |
| ------- | --------------------------------------------- | ----------------------------------------- |
| passed  |                                               |                                           |
| failed  | `link_pattern:no_match`: the link names no id | the exchange file that answered the fetch |
| failed  | `link_pattern:other_address`: another id      | the exchange file that answered the fetch |
| failed  | `link_pattern:no_links`: no document has one  | the fixtures directory                    |
| failed  | `link_pattern:no_fixtures`, `:fixture_miss`   | the fixtures directory                    |

A reason is a code and the name a file name: no link, id or upstream text leaves the
harness. `loom-source-sync qualify` prints the check after the words, and with `--json`
as a top-level `link_pattern_check`, and exits 1 when it failed, as for a failed word.
The check is not one of the report's `checks`: a commit to a server whose claim answer
lists `link_patterns` carries the pattern on every done commit as `link_pattern`, and
with a report its check as `link_pattern_check`. The server stores the pattern for the
assigned digest and the check inside the stored report. `conformance.link_pattern_for`
answers the pattern only while the stored report of the assigned digest, one this build
reads, holds a passed check, so a pattern of another digest, one never checked, or one
that failed resolves no link. A pattern the server's copy of the rules refuses is stored
as none and logs `source link pattern refused` with the rule. A server that does not
list `link_patterns` is sent neither field, so the pattern stays unserved until a turn
to a replica that lists it.

### Revisions

A new profile digest on an assigned source is a revision of its spec, and takes effect
only once it qualified under its own digest and a namespace admin approves it. The
operator mounts the revision beside the assigned spec, on a worker that then holds both
digests. A namespace admin asks for its qualification with `knowledge.source.sync_now`,
`qualify: true` and the revision's `profile_digest`; the request is kept in the sync
state in place of any revision asked for before (`qualify_revision`), and `profile_digest`
without `qualify` is refused (`profile_digest_needs_qualify`). The next claim of a worker
that holds both digests and lists `qualify_revision` in its `features` is a turn bound to
the revision: its `profile_digest` is the revision's and its `qualify` names `revision`.
A request for the assigned spec made with the revision's or since goes first; one made
before it waits, so a request no turn answers, as for a spec that sends no report, holds
back no revision asked for later. The worker runs the harness on the revision, puts the
access probe when asked, and lists nothing; the server refuses any other put of that
turn as invalid input (`revision_turn`), since its copy would be read through a spec no
admin approved. A revision with no `conformance` block reports that it claims no word.
Its last commit sends the revision's declared contract as `revision_contract`, never as
`contract`, and the server records the
report, the contract and the link pattern in a record beside the assigned spec's
(`qualification_revision`), answering `stored_revision`. The assigned spec's report, its
contract, its pattern, the cursor, the counts and the schedule are left as the claim found
them, so the source's next turn runs under the assigned spec at once. The claim of a
turn bound to the revision is its try: a request newer than that claim makes it due
again, and a turn that sent no report, or whose last commit never landed, is asked again
a day after its claim, while the source's turns run under the assigned spec.

`knowledge.source.worker_assign` with the revision's digest is the approval, and its
preview answers the same. It is refused with 422 `BAD_CONFIG`:

| Reason                 | Refused when                                                                                                                                                                   |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `revision_unqualified` | no live report of the revision's digest is recorded; the message names the worker upgrade a build that runs no revision turn needs                                             |
| `link_pattern_failed`  | the revision declares a link pattern whose check failed, or never ran (`not_checked`, a spec with no `conformance` block); `detail.rule` and `detail.fixture` name the failure |
| `rung_unproven`        | the record does not prove a rung an admin chose on the card for a data set the revision declares, or one the call sends                                                        |

The rungs checked are those an admin chose on the card and those the call sends. A rung
sent is checked as on any change ([the admin's choice](#the-admins-choice)). A rung an
admin chose on the card is held to its words alone: the revision's terms and lag bounds
cut it in the view, as any new spec's do, and refuse no approval. A stored choice this
build cannot read or rank reads as `none` and is left on the card as it is. A rung no
admin chose is computed from the proven words, so it follows the revision's. An
accepted approval writes the registry row, then carries the record into the sync state,
read again under the same sources lease so it keeps the full turn an access switch of
the same call asked for. The record becomes the assigned spec's report, declared
contract and link pattern, and the turn that reported becomes the digest's last try, so
its next `nightly` run is a day after that turn. A request made since for another
revision stays, and that revision is qualified as before. A write that fails after the
row leaves the new digest with no report, which proves nothing. The contract view shows
a namespace admin the revision that waits (`revision`): its digest, when it was asked
for, its words and link pattern as its record holds them, its report, and whether an
approval would pass now (`approvable`, `refusal`), by the checks the approval makes.

## Terms

A source's terms are one of `allowed` (copies with no bound), `bounded` (copies kept for
a number of days) or `forbidden` (no copies). An admin may tighten the spec's terms and
never loosen them: `tighter_terms` keeps the stricter of the two, and of two bounded
terms the fewer days. An admin's terms as strict as the spec's are kept, so the admin's
note is the one shown; `looser_terms` judges the storage, days and `outside_bodies` alone,
never the note.

Terms may also say whether a mail source stores the bodies of messages from senders
outside the organization: `outside_bodies` is `allow`, `deny`, or left out. Of the spec's
and the admin's, `tighter_terms` keeps `deny` when either says it and `allow` only from the
spec, so an admin's terms that leave it out keep the spec's word, and an admin's `allow`
over a spec that denies it or leaves it out is refused `terms_looser`. A body is stored
only under `allow` ([mail sources](../guides/mail-sources.md#senders)). A worker declares
the word only once the server lists `mail_terms` among a claim's `server_features`.

## Modes

Each data set reads at one rung of a ladder, lowest first:

| Rung         | Serves                                         | Needs, any one set                                                                                  |
| ------------ | ---------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `none`       | nothing from the source                        | nothing                                                                                             |
| `live`       | a read at request time                         | `live_ops`                                                                                          |
| `cache(ttl)` | a read at request time, kept for `ttl` seconds | `live_ops`                                                                                          |
| `rolling(N)` | copies kept for `N` days                       | `listing`                                                                                           |
| `index`      | indexed copies kept in step                    | `listing`, `list_changes`, `removal_evidence`; or `listing`, `list_changes`, `complete_enumeration` |

Two words join a rung's every set. `service_auth` joins `rolling` and `index` when a team
credential reads the source; a person's own namespace, or a reader that needs no
credential, does not need it. Every rung that keeps copies (`cache`, `rolling` and
`index`) also needs the word that proves who may read them, by the source's `access`
(`ACCESS_WORDS`):

| `access`    | A copy rung also needs                                                    |
| ----------- | ------------------------------------------------------------------------- |
| `namespace` | nothing: every reader of the namespace reads the copies                   |
| `mirrored`  | `document_permissions`: each copy carries its item's access list          |
| `observed`  | `person_listing`: a copy is read by the people whose own listing holds it |

Over an `access` value the build does not know, no rung that keeps copies is provable:
a build never keeps a copy whose readers it cannot check. A rung is provable when every
word of one of its sets is declared by the data set and proven; `none` always is.

Three ceilings bound the mode:

- The capability ceiling is the highest provable rung.
- The terms ceiling is `live` for `forbidden` terms, `rolling(N)` for terms bounded to `N`
  days and `index` for `allowed` terms.
- The admin's choice, when there is one.

The computed mode is the lowest of the three. Of two ceilings on one rung, the shorter rolling
window or cache TTL is lower. When the lowest is not provable, the mode steps down to the
highest provable rung below it, ending at `none`. Terms that forbid copies with
`live_ops` unproven therefore give `none`, never a copy. Terms bounded to 30 days over a
data set that proves `index` give `rolling(30)`, and an admin's `rolling(7)` under them
gives `rolling(7)`. An admin's choice off the ladder, such as `delegated`, cannot be
ranked against the other two, so it bounds the mode at `none`. `Mode.missing` names the
unproven words of the cheapest way one rung above the capability ceiling, and is empty
when that rung has no set, as a copy rung over an unknown `access` has none.

An admin's choice is checked before it is kept (`check_choice`): `delegated` is reserved
and refused (`ModeNotBuilt`); a rung none of whose sets holds is refused naming the
missing words of its cheapest set (`RungUnproven`); and a choice above the lower of the
capability and terms ceilings is refused (`RungAboveCeiling`), by the same order as the
computed mode: `rolling(60)` under a `rolling(30)` ceiling is refused, and so is a
`rolling` choice with no window. The check computes the capability ceiling from the
source's words, whatever ceiling its caller passes, so a copy rung over an unknown
`access`, which misses no word, is refused as above a ceiling that is at most `live`. A
kept choice is therefore always provable and computes as itself.

### Quality tiers

| Mode         | Tier                                                                     |
| ------------ | ------------------------------------------------------------------------ |
| `index`      | `indexed_namespace` for a namespace-wide source, else `indexed_mirrored` |
| `rolling(N)` | `rolling`                                                                |
| `cache(ttl)` | `cached`                                                                 |
| `live`       | `live`                                                                   |
| `none`       | `fetch_only` when an address can still be fetched, else none             |

`indexed_mirrored` ("Indexed, per reader") holds for a mirrored and an observed source
alike: each reader finds only what they may open upstream, so the tier never claims reach
over the whole namespace. The card decides its items and clocks per reader by the same
test, any `access` but `namespace`, so an observed source's items and clocks show as a
mirrored source's do.

## The admin's choice

A namespace admin sets four parts of a source's contract with `knowledge.source.update`,
or with `knowledge.source.worker_assign` when assigning a worker source. Each is stored in
a column of the source's card (`mode_choices`, `lag_bounds` and `terms_override` as
canonical JSON, `deletion_lag_action` as its value) by the one card write, beside any
other card field of the call:

- `modes`: the rung of each named data set, in the shape of a card's `RungView`, so a
  rung read from a card is sent back unchanged. `null` for a data set removes its
  choice, also for a data set the spec no longer declares; leaving the field out keeps
  every choice.
- `lag_bounds`: the bound of each clock in seconds (`content_s`, `permissions_s`,
  `discoverability_s`, `deletion_s`), 60 to 31,536,000.
- `terms`: `allowed`, `bounded` with `bounded_days`, or `forbidden`, with an optional
  `note` and an optional `outside_bodies` (`allow` or `deny`), taken only once every live
  process reads it. The note is card text: `catalog_admin.check_note` runs the card's lint on it,
  with no link allowed since the view reads no origin of the source, and a refusing
  finding refuses the call with reason `description_lint` before the checks below.
- `deletion_lag_action`: what reads do once the deletion clock is past its bound. `flag`,
  the default, shows the clock `behind`; `withhold` leaves the source's documents out of
  every read and makes searches of its namespace scan instead of reading the vector index,
  which costs more CPU for each search ([the withhold action](#the-withhold-action)). A
  mirrored source or a worker copy always withholds, and its contract view answers
  `withhold`.

```bash
loom call knowledge.source.update namespace=support name=team-wiki \
  modes:='{"documents": {"name": "rolling", "days": 28}}'
```

`contract_choice.validate_change` checks a change against the source's declared
contract and the words it is proven to keep, and refuses the first check that fails with
422 `BAD_CONFIG` and a `detail.reason`; nothing is written:

| Reason                     | Refused when                                                                                                                                                                                                                                                                                        |
| -------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `unknown_data_set`         | a rung for a data set the source does not declare; the message lists those it does                                                                                                                                                                                                                  |
| `mode_not_built`           | the reserved rung `delegated`                                                                                                                                                                                                                                                                       |
| `lag_bound_looser`         | a bound above the spec's, or the deployment's when the spec declares none; the deletion bound also above `knowledge_source_deletion_lag_max_seconds`                                                                                                                                                |
| `terms_looser`             | terms looser than the spec's by storage, days or `outside_bodies` (`looser_terms`); the note is not compared                                                                                                                                                                                        |
| `rung_unproven`            | a rung none of whose word sets is proven; `detail.missing` names the cheapest set's unproven words and the message every way to prove it. A copy rung over an `access` this build does not know has no word set and misses nothing (`detail.missing` is empty)                                      |
| `terms_ceiling`            | a rung above what the terms allow, `rolling(60)` under terms bounded to 30 days for example                                                                                                                                                                                                         |
| `cache_ttl_over_bound`     | a `cache` sent with a `ttl_s` above the permissions bound the change leaves, or a stored one of a declared data set when the change moves that bound                                                                                                                                                |
| `rolling_days`             | a rung for a data set of a rolling Drive source, whose mode is `rolling(rolling_days)`: a shared source sets `kind_options.rolling_days` instead, and a connected or crawl one keeps the default window ([rolling sources](source-governance.md#rolling-sources)); clearing a choice is not refused |
| `deletion_always_withheld` | `flag` for a mirrored source or a worker copy, which always withholds past its deletion bound                                                                                                                                                                                                       |

An unproven rung on a worker source says to qualify the source and set the rung again; on
a native kind it names the kind and the highest rung its release proves. A new
assignment's spec has no report yet, so any rung but `none` is refused until a turn
qualifies it. A new digest on an assigned source is checked against the record of its
qualification instead ([revisions](#revisions)). Bounds and terms are judged against the
spec's, never against an earlier choice, so an admin who tightened one can set it back
up to the spec's. A stored cache of a declared data set is held to the permissions bound
only by a change that moves that bound, which is refused unless the same call shortens
or removes the cache; a bound tightened without the admin, by a new spec or the
deployment's setting, cuts the cache in the view and refuses no change. The choice of a
data set the spec no longer declares, after a new spec or while a new assignment has no
contract stored, is not read and binds no check; it applies again, held to the ceilings
and the permission bound, if a later spec declares that data set. A stored choice this
build cannot read reads as `none` for every data set and is replaced whole by the next
`modes`; unreadable terms read as `forbidden` until terms are sent, and an unreadable
bound as the spec's. A stored deletion action this build cannot read reads as
`withhold`. The audit row of either op names the values sent, the terms' note only as
sent or not.

### The declared contract

A native kind's contract is its release's: one data set, `documents`, holding the words
the kind declares ([native kinds](#native-kinds)), the deployment's bounds and the kind's
terms. A worker spec declares its own in its `conformance` block (`contract`: data sets
and the words claimed for each, lag bounds, terms and credential mode), which the
profile digest covers. Every done commit of a turn sends it as `contract` to a server
whose claim answer lists `contract_declared`, and the server stores it in the source's
sync state for the assigned digest, so a commit an older replica dropped is repaired by
the next one. A contract of another digest, or none, gives one data set, `documents`, the
deployment's bounds and terms that allow copies. A stored contract is read ignoring keys
this build does not know, so one a later build stored keeps its data sets, bounds and
terms after a rollback; one this build still cannot read gives one data set,
`documents`, the deployment's bounds and terms that forbid copies. A declared bound only
tightens the deployment's, a data set that names no word holds every word the report
claims, and a word this build does not know is ignored. The contract declares; only a
report proves.

## The contract view

`knowledge.source.list`, `knowledge.source.inspect`, a write of a contract field and the
catalogue's card answer one `contract`, built by `contract_view.view` from the source,
its sync state and its card's columns: the engine, each word's state, the effective lag
bounds and terms (the tighter of the spec's and the admin's), the credential mode, and
each data set's mode with its ceilings and the admin's choice. The card's `mode`,
`capabilities` and `data_sets` are read from it, so the list and the catalogue cannot
disagree; the card's `mode` is its lowest data set's (`card_mode`), so it never shows more
than every data set serves. A stored `cache` choice is cut to the permissions bound
before the mode is computed (`within_bound`), so a bound tightened after the choice also
shortens the cache. A namespace admin alone is shown the spec digest of a worker source,
the stored qualification report (`qualification`, with `requalify` while it is set), a
requested run no turn claimed since has reported on (`qualify_requested_at`), why a
word is unproven, why the link pattern's check failed and the revision that waits for
approval (`revision`); anyone else gets `''` for the digest. Every reader is shown the
spec's link pattern and whether its check passed (`link_pattern`), by the rule
`conformance.link_pattern_for` serves it by, and whether a proven `person_listing` is
enumeration complete (`enumeration_complete` on its word). The terms' note is `''` while
the card's lint refuses it, so a note a later lint rule catches, or one a spec declares,
is never shown unchecked. The catalogue fills `contract` only when `fields` names it, since
it repeats the card's mode, words and data sets. When the cards cannot be read, list and
inspect answer no `contract` and note the answer partial (`contract_unread`) rather than
show a mode without the admin's choice. The clocks on a card are judged against the
deployment's bounds.

## Mode advice

Once a day for each namespace, the governance pass's advice leg
(`server/knowledge/app/mode_advice.py`) reads three figures of each source over the last
`knowledge_mode_advice_window_days` days, one namespace-wide statement each, all at once
and each with a 60-second deadline:

- the requests that read the source's indexed copies, from both receipt tables, a live
  leg's receipts aside (`mode_signals.source_reads`). While answers write no receipt
  (`read_receipts_enabled` off, or a live replica older than the receipts' migration), a
  missing receipt is no missing read, so a source's reads are counted only once answers
  have written receipts for the whole window, as the daily runs saw it: each generation
  keeps the time a run first saw them written (`receipts_since`), and a run that sees
  them off clears it. Until then the statement does not ask for the source;
- its embedding and extraction spend, the card's ledger read over the window
  (`catalog.source_costs`);
- its `live.leg` audit rows (`audit_reads.leg_signals`): legs a day, the p95 of a leg's
  time over the deadline a leg gets when its request names none
  (`knowledge_live_search_timeout_s`; a leg cut off at its deadline counts as the whole),
  the share rate limited, the legs skipped for want of an identity, and the share that
  repeat a call (its operation's and parameters' digests) within one bucket of the
  source's permission lag bound. A private run's row, which holds no outcome, is left
  out.

The settings named `knowledge_mode_advice_*` turn the figures into at most one move per
data set, the first rule that holds and gives one:

| Rule            | Read at               | Holds when                                                                                                                                                | Moves to                                                                                                                                                                                              |
| --------------- | --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `promote_index` | `live`                | legs a day reach `promote_reads_per_day`, and the p95 share passes `latency_share` or the rate-limited share passes `rate_limited_share`                  | `index`, or the ceiling below it when that keeps copies by listing: `rolling(N)` under terms bounded to `N` days (`capped_by_terms`), `rolling(28)` when `index` is unproven (`capped_by_capability`) |
| `promote_cache` | `live`                | the repeat share reaches `cache_repeat_share`                                                                                                             | `cache` kept for the permission lag bound, at most 86,400 seconds; none under 60                                                                                                                      |
| `demote_live`   | `index`, `rolling(N)` | the source's first full listing ended before the window began, reads a week are under `demote_reads_per_week` and the spend reaches `demote_min_cost_usd` | `live`                                                                                                                                                                                                |

A move's target is one the admin could set: its words proven, at most the lower of the
capability and terms ceilings (`check_choice`), a cache within the permission bound, and
above (a promotion) or below (a demotion) the rung the data set is read at now. Every
move starts or ends at `live`, and `live` and `cache` need `live_ops` proven: no native
kind's release proves it yet, so today only a source whose worker's qualification report
proves its live operations is given a move. A figure left unread gives no rule that
needs it a move. A failed read of the cards, sync states or figures cancels the
namespace's other reads and writes a generation that carries each source's stored
moves, with the time their figures were read, while those figures stand as a catalogue
count does (six days, a day short of the stats table's TTL), and none after that. No
move is counted dismissed, the failure is noted on the pass, and the namespace waits a
day like any other, so one whose read keeps failing never goes first in every pass. A
leg, a receipt and a ledger row name no data set, so the figures are a source's, and a
source that declares more than one data set gets no move. A mirrored source's copies are
read and paid for in its mirror, which the leg does not read, so it is never advised to
drop them. A rolling Drive source's mode is its window, which only a rolling rung can
change.

Each run writes one generation of one `advice` row per source to
`loom.knowledge_source_stats`, a generation with no move included, in one insert per
namespace under the lease `mode-advice:<org>:<namespace>`, which another replica holding
it leaves to a later pass, and in the org's context, so its statements count as the
org's usage. Just before the write, the namespace's active sources are read again: a
source removed or replaced since the pass read it gets no row, nor does any source of a
namespace being erased, whose erasure retires its sources before it deletes the
namespace's stats. A namespace is due when one of its active sources has no generation
from the last day, the oldest first. The leg runs after every other leg of the pass and
starts no namespace in its last 300 seconds: a namespace's reads take four steps of up
to 60 seconds each (its newest advice, its cards and sync states, its signals, its
registrations read again), then the write. The leg reads and writes nothing until every
live replica runs the stats table's migration, so every build that erases a namespace
deletes its advice. Only the leg and an admin's mode change write advice; a card read
never does.

The card's `mode_advice` holds the newest generation's moves that still apply, with
`computed_at` the time their figures were read: a move shows while its data set is read at
the move's `current` rung and its `to` is a rung the admin may set now. A move's `signals`
go to a namespace admin alone, since they include spend, and `applicable` is true for a
caller with the namespace's admin grant, the check `knowledge.source.update` makes. The
spend and the reads of a source whose copies live in the namespace are taken over every
copy, a hidden one's included, so where the card's counts are withheld
([counts over every document](labels.md#counts-over-every-document)) no move carries
`signals` and a `demote_live` move, which reads both, is left out. An admin
applies a move by sending its `to` unchanged, which `RungChoice` takes as it is:

```bash
loom call knowledge.source.update namespace=support name=team-wiki \
  modes:='{"documents": {"name": "rolling", "days": 28}}'
```

On a rolling Drive source the same move is `kind_options:='{"rolling_days": 28}'`. After
either call commits, the source's advice is written again without the moves of the data
sets it set, one millisecond after the generation it replaces so the daily clock stays.
The counter `loom.mode_advice` counts each move `issued` by a run, `applied` when the rung
set is the move's target and `dismissed` when the admin set another rung or a later run
no longer gives it. Each run logs `mode advice computed` with the namespace, its sources
and moves, and a failed read is logged by name with the org and namespace.

## The four clocks

Each clock compares the time of its evidence with its bound, in seconds. `default_bounds`
gives each clock's default from the values its caller passes, and `clock_state` gives
its state:

| Clock             | Evidence                                                 | Default bound                                                                 | Past the bound                                                                              |
| ----------------- | -------------------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `content`         | the last sync                                            | three times the caller's `sync_interval_s`                                    | `behind`                                                                                    |
| `permissions`     | the last complete access listing                         | the caller's `acl_stale_s`                                                    | `withheld`                                                                                  |
| `discoverability` | the last observation of the groups the access lists name | the caller's `acl_stale_s`                                                    | `withheld`                                                                                  |
| `deletion`        | the last complete listing, which shows what is gone      | the caller's `deletion_max_s`, or its `worker_withhold_s` for a worker source | `withheld` when the caller passes `always_withhold` or the `withhold` action; else `behind` |

A clock within its bound is `current`. A clock the caller marks as not applying is
`not_applicable`: discoverability for a source with no group grants, for example.
Evidence that cannot be read, a bound of zero or less, or a time more than 300 seconds
ahead counts as past the bound, so an unknown clock never reads `current`.
`deletion_incident` is true past twice the deletion bound, or when the deletion evidence
cannot be read.

`tighter_bounds` keeps, per clock, the smaller of the spec's bound and a positive admin
value, so an admin may tighten a bound and never loosen it. `clamp_deletion` caps a
declared deletion bound at the caller's `deletion_max_s`.

### Clocks on a card

The governance worker's catalogue leg computes each source's clocks at every refresh
(`catalog_stats.clocks_of`) and keeps them in the source's clocks row of
`loom.knowledge_source_stats`. `knowledge.catalog` answers them on its card
([catalogue](../features/knowledge.md#catalogue)) with each state judged again at read
from the clock's time and bound (`catalog_stats.judged`), so a state never outlives the
refresh that wrote it. The bounds come from the settings:
content three times `knowledge_source_sync_interval_seconds`, permissions and
discoverability `knowledge_source_acl_stale_seconds`, and deletion
`knowledge_source_deletion_lag_max_seconds`, a worker source's
`knowledge_source_worker_copy_withhold_seconds` clamped to it. Content reads the last
complete turn, else the last sync; deletion reads the last full listing; a worker
source's both read its last verified turn. Permissions applies to a mirrored source
alone, discoverability to none yet. Mirrored and worker copies always withhold on the
deletion clock. A source shown to every reader of its namespace follows its admin's
deletion action, `flag` unless set, and with no full listing within twice its bound is
an `ops.incidents` incident of kind `source_contract` with reason `deletion_lag`; a
source with no full listing yet is judged from when it was added, so a new one raises
none before its first listing could complete. The clocks row keeps from when the source
raises it, and `ops.incidents` compares that time with its own, so the incident starts
on time between refreshes. A removed source, or a source of a deactivated namespace,
raises none: no pass refreshes it, and its last clocks row stays until the table's TTL.

### The withhold action

A source shown to every reader of its namespace whose admin chose `withhold` leaves its
documents out of every read while its deletion clock is past its bound
([document sources](document-sources.md#a-source-past-its-deletion-bound)). The clock is
judged at each read from the source's newest clocks row (`modes.native_withheld`): its
stored deletion time against its stored bound, never the state the row was written with,
so a source within its bound stays served until the bound passes, however late the next
refresh. A source with no clocks row, a row whose body this build cannot read, or a row
older than an hour and than its deletion bound is withheld: its clock is unknown. A
withhold card whose source is removed counts for no source added again under its name.

### Card examples

A card's examples are the questions its admin says the source answers, each with the
facet tags it filters by, the fields it relies on, and optionally the read that answers
it and what the answer must show
([card examples](../features/knowledge.md#card-examples-and-field-checks),
[example questions](../features/knowledge.md#example-questions)). `catalog_probe.run`
runs each example the card shows as a viewer of the namespace in no group, so it proves
what any reader finds and nothing a mirror's access lists keep to their readers; its
results index the shown list, so an example the lint now catches is neither run nor
shown. For each it first searches the catalogue for the question and records where the
card ranks, then makes the example's read: its expected call, kept to the namespace by
`namespace_scope: "this"` and the reserved arguments, else a search of the source's
copies. The row holds outcomes, reasons and ranks, never what a read answered. The probe
calls each op's handler without the read receipts and served keys a request records,
since its answers reach no one. It calls them past the transport, so it passes the
namespace's gate itself first: a collection admits only through grants and a restricted
namespace only through a grant of the reader's own, and the probe holds none, so there
every example is `unknown`. It takes no lease: it writes only its probe row in the
source's namespace, and of two runs at once the newest row is read. The update that
changes the examples starts a run without waiting for it; the catalogue leg's probe lane
runs the examples again when the probe row was made for other examples (it names their
digest) or is a day old, one card at a time beside the retags. A run that could not make
an example's read, or whose read missed while it noted a part it could not read (a
mirror's unread evidence), records it as `unknown`, which flags nothing, so an embedder
or evidence outage raises no incident; so does a read refused with a 429 or a 5xx, or
failing any other way than a refusal, while any other 4xx, and arguments the op no
longer takes, are the example's fault (`call_refused:<CODE>`). With the embedder down
the catalogue search serves only the cards a question names, so the card's place is
none rather than 0. A failed check of a mirror's candidates is noted for no reader, so
that the answer says nothing of what matched, and the probe reads it as any reader does:
`no_hit`.

A source's fields come from the server, not from its worker. At the end of a full
listing that completed (a worker's `done` commit of a whole listing, a native turn that
was full, complete and `ok`, or a complete and `ok` `github` turn that ended a
repository's full listing once every repository has had one: `TurnResult.listed_whole`),
`catalog_probe.record_fields` starts a task that reads the distinct tag prefixes of the
source's live copies and keeps them in its fields row, so neither the commit's answer
nor the sync turn waits for the read. The row is shown to every reader of the namespace,
so it reads only the copies that carry no removal entry, as the document set counts do
([counts over every document](labels.md#counts-over-every-document)). After such a
listing those copies are the documents it listed, the unchanged ones a worker did not
send included, so a field only unchanged documents carry is never flagged as missing. An
example field outside that set is missing. When it changes the verdict, or the last
probe flags the card, the examples run again, so a card flagged before its source's
first listing clears once that listing ends. A mirrored source's fields are not read:
the governance figures are public and nothing of a mirror leaves it.

A probe row that flags its card is an `ops.incidents` incident of kind `source_contract`
with reason `card_probe_failing`, in the same statement as `deletion_lag`
(`catalog_store.contract_incidents`), and each governance pass publishes the count of
active sources whose newest probe row flags their card as
`loom.catalog.cards_probe_failing`, which the alert `LoomCatalogCardProbeFailing` reads.

## Native kinds

Each native kind declares a fixed set of words (`NATIVE_WORDS`). A word it holds in
part is proven with reason `partial`. The freshness target is the p95 time from an
upstream change to a searchable copy that the kind aims for: a reporting target, apart
from the content clock's bound.

| Kind         | Declares                                                                                                                                                              | In part         | Freshness target |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------- | ---------------- |
| `slack`      | `listing`, `revisions`, `removal_evidence`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops`                  | —               | 30 minutes       |
| `linear`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops` | `identities`    | 30 minutes       |
| `github`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `complete_enumeration`, `service_auth`, `live_ops`                                       | `subscriptions` | 30 minutes       |
| `notion`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `service_auth`, `live_ops`                                                               | `listing`       | 1 hour           |
| `gdrive`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops` | —               | 30 minutes       |
| `recording`  | `document_permissions`                                                                                                                                                | —               | —                |
| `repository` | `listing`, `revisions`, `removal_evidence`, `list_changes`, `complete_enumeration`, `service_auth`                                                                    | —               | 1 day            |

The `slack` row is a private channel's. A public channel's items are namespace-wide, so
it needs no `document_permissions`. The `recording` row is a participants audience's: each
meeting's copy is read by its host, its participants with an email and the source's
groups. A namespace audience's copies are namespace-wide, so it needs no word, and the
kind declares no other, so its card shows no word CI does not prove.

### Release proof

Each adapter in `tests/integration/native_conformance.py` reads through the calls its
kind's sync makes, replaying `tests/fixtures/native_conformance/<kind>/`. A kind whose
sync reads its whole listing in one call is listed in pages of two. The `repository`
adapter replays the documents leg's git reads (`head_sha`, `ls_tree_blobs`,
`show_file`) as calls by those names. The `github` adapter walks each epoch as a turn
does, by `updated_at` from the stamp the epoch before left, proves a deletion by the
issue's own lookup, records the installation's read-only permissions as its granted
scopes, and replays the fresh read of a cited issue as its live operation. The
`recording` adapter lists one person's meetings over the first window a turn of a
source that reads people lists, then reads each meeting's participants as the turn
does. It records one epoch, which `document_permissions` alone reads, with a meeting
whose participants the store does not report, which only its host and the groups read.
A word no adapter proves stays unproven on every card:

- `identities`: no adapter records an identity reader.
- `live_ops`: only the `github` adapter records a live operation.
- `service_auth`: only the `github` recording holds the granted scopes, from which the
  criterion reads a read-only credential.
- `subscriptions`: the word has no criterion.

| Kind         | Proven                                                                                                         | Also unproven                                                               |
| ------------ | -------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `gdrive`     | `listing`, `list_changes`, `revisions`, `removal_evidence`, `document_permissions`                             | `complete_enumeration`                                                      |
| `github`     | `listing`, `list_changes`, `revisions`, `removal_evidence`, `complete_enumeration`, `service_auth`, `live_ops` | —                                                                           |
| `linear`     | `listing`, `revisions`, `removal_evidence`                                                                     | `list_changes`, `complete_enumeration`, `document_permissions`              |
| `notion`     | `listing`, `list_changes`, `revisions`, `removal_evidence`                                                     | —                                                                           |
| `recording`  | `document_permissions`                                                                                         | —                                                                           |
| `repository` | `listing`, `revisions`, `complete_enumeration`                                                                 | `list_changes`, `removal_evidence`                                          |
| `slack`      | `listing`, `removal_evidence`                                                                                  | `revisions`, `list_changes`, `complete_enumeration`, `document_permissions` |

Why each of those stays unproven:

- `complete_enumeration`: the `gdrive`, `linear` and `notion` syncs retire a document
  that a whole listing misses only when its lookup reads it gone, so their adapters end
  no listing complete. The `slack` history may end above the channel's older messages.
- `list_changes`: every `linear` turn reads each project's whole list, and the
  `repository` leg compares the head's whole tree with the stored documents. The
  `slack` history lists a thread by its first message, so the sync finds a reply to an
  older thread by reading that thread again.
- `removal_evidence` (`repository`): the leg looks up no single path. It retires a path
  that the head's tree no longer selects.
- `revisions` (`slack`): a thread's revision is its newest reply's time, so an edit
  keeps it. The sync reads an edited thread again by the edit's time.
- `document_permissions`: the `linear` adapter reads no permission list. The `slack`
  sync removes the copies of a channel that turns private, so no `slack` copy carries
  an access list.

## Person listing

A kind lists per person when each person's own credential lists only what that person
may open, lists and opens nothing more once that person's access is removed, and returns
the same content of an item to two people with different rights. Three probes check this
on recorded walks against a ground truth, and one pure function decides it
(`loom_source_worker.person_listing.judge`). A copy rung over an observed source needs
the word ([modes](#modes)), and `conformance.person_listing_proof` answers whether a
source proved it ([the proof](#the-proof-of-person-listing)).

| Probe              | Fails when                                                                                                                                                          | Rule                               |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------- |
| soundness          | the denied person's listing names the item another person exposed to the integration; else a person's listing names an item the ground truth does not let them open | `listed_exposed`, `listed_denied`  |
| revocation         | after the access is removed, the person's listing still names the item, or an open of it under their credential returns it                                          | `revoked_listed`, `revoked_opened` |
| content invariance | the item fetched under two persons with different rights differs; a part only one of them opens that the kind lists as its own item leaves the item equal           | `content_differs`                  |

The probes run in that order and the first failure is the verdict, `<probe>:<rule>`. The
ground truth is stated from the upstream's own record of who may open each item, never
from a listing, which would prove a listing against itself. An open under a person's
credential is never evidence of soundness either, because the integration may open what
another person exposed to it, so an observation holds what was listed and fetched and
nothing about what was opened.

`enumeration_complete` is computed with every verdict: it is true only when every
person's walk ended complete, none ended complete only after a page error, and each
listing equals that person's ground truth. When it is false, an item missing from a
person's listing says nothing about whether they may open it. A `notion` walk never ends
complete, because the store's search is not an inventory of what a credential can open.

`judge` refuses a ground truth that breaks a rule, naming it: fewer than two or more than
eight persons (`persons`); a name other than a lowercase letter followed by at most 15
lowercase letters, digits or underscores (`person_name`); more than 10,000 ids for one
person (`too_many_ids`); an exposed item its exposer cannot open (`exposed_by`) or the
denied person can (`exposed_denied`); a revoked item its person cannot open (`revoked`);
an invariant item not open to two different persons whose ground truths differ
(`invariant`); and a value of another shape (`shape`). It refuses observations without
exactly one for each person, the revoked person's second epoch or both invariant persons'
digests of the item (`observations`).

### In a qualification

A spec claims `person_listing` in its `conformance` block like any other word. Its
fixtures hold the ground truth as the manifest's `expect.person_listing`, in the shape of
the `ground_truth.json` below, and one recording a person and epoch, each made under that
person's own credential:

```text
<fixtures>/
  manifest.json          expect.person_listing: opens, exposed, revoked, invariant
  persons/<person>/e0/   the person's walk and opens
  persons/<person>/e1/   the revoked person's, after the access was removed
```

The tree counts in the fixtures' digest and bounds. A person directory the ground truth
does not name, a person name `judge` refuses, or a ground truth that breaks one of its
rules refuses the manifest, and every claimed word fails `fixtures_manifest`.

For each person of `opens`, the criterion reads that person's `e0` through the spec's own
reader, a fresh reader for each epoch: a full walk, a second walk whose second listing
call fails, and for an invariant person the item, digested over the title, text and type
Loom stores. For the revoked person it reads `e1`: a full walk and an open of the revoked
item. An open the upstream refuses (`denied`, `access_revoked`, `not_found`) counts as
refused and a returned item as opened; any other failure of that open fails the word
`transient_open`, so an outage never proves a revocation. `judge` then decides:

| Result | Reason                                                                                                                                                  |
| ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| proven | empty, with `enumeration_complete`                                                                                                                      |
| failed | `soundness:listed_exposed`, `soundness:listed_denied`, `revocation:revoked_listed`, `revocation:revoked_opened` or `content_invariance:content_differs` |
| failed | `no_person_fixtures`: no `expect.person_listing`, a person without `e0`, or the revoked person without `e1`                                             |
| failed | `transient_open`, or `fixture_miss` for a request no recording holds                                                                                    |

A listing of one page makes no second call for the faulted walk to fail, so how the
reader answers a page error is unproven, and that person's walk counts as ending
complete only after a page error. A walk that goes on from a checkpoint names only the
rest of the listing, so its last page never reads complete either. A proof is
enumeration complete only when each person's listing spans at least two pages of the
reader's page size and fits in one listing call: a mapped reader reads at most its
mapping's `max_pages_per_turn` pages a call.

The word has no live check. A turn holds one credential, so the offline result stands
at the live stage, and the live part is the recording under each test person's
credential ([recording per person](source-mapping.md#recording-per-person)). The sets
under `source_worker/tests/fixtures/conformance/person_listing/` seed each result through
the example mapping.

`loom-source-sync qualify`, `loom knowledge source sync-now --qualify` and
`loom knowledge source list` print a proven `person_listing` with
`enumeration complete` or `enumeration incomplete`, as the Catalogue card and a source's
Contract section do; on the dashboard the words' title says what each tells of an item
missing from a person's listing. A `--json` answer that holds a proven `person_listing`
result or word view holds `enumeration_complete` with it.

### Record a kind

`source_worker/qualification/record_person_listing.py` records the `notion` kind. A
person with test accounts runs it; CI never calls the upstream and replays the committed
sets instead.

1. Set up a test workspace of synthetic pages with at least two test accounts that have
   different rights, each connected through the kind's connected-account integration. No
   page or account names a real person.
2. Write `ground_truth.json` from the store's sharing view of each page, never from a
   listing. It holds a page only one person opens, a page the other person shares with the
   integration that the first cannot open (`exposed`), a page both open, with a part only
   one of them opens where the store allows (`invariant`), and the page whose access is
   removed between the two epochs (`revoked`). Each person is keyed by a neutral name, and
   each id is written in the dashed form the API returns:

   ```json
   {
     "opens": {
       "a": [
         "00000000-0000-4000-8000-000000000001",
         "00000000-0000-4000-8000-000000000003",
         "00000000-0000-4000-8000-000000000004"
       ],
       "b": ["00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003"]
     },
     "exposed": { "item": "00000000-0000-4000-8000-000000000002", "by": "b", "denied": "a" },
     "revoked": { "person": "a", "item": "00000000-0000-4000-8000-000000000004" },
     "invariant": { "item": "00000000-0000-4000-8000-000000000003", "persons": ["a", "b"] }
   }
   ```

3. Record the first epoch with one `--person` for each person of `opens`, into a
   directory outside the repository: a raw recording holds upstream ids and is never
   committed. Each token file holds one person's token, which is read once and never
   printed, written or recorded.

   ```bash
   python source_worker/qualification/record_person_listing.py record --kind notion \
     --epoch e0 --ground-truth ground_truth.json \
     --person a=a.token --person b=b.token --raw-out /tmp/person-listing
   ```

4. Remove the revoked person's access to the revoked page in the store, then record the
   second epoch for that person into the same directory:

   ```bash
   python source_worker/qualification/record_person_listing.py record --kind notion \
     --epoch e1 --person a=a.token --raw-out /tmp/person-listing
   ```

5. Neutralize the tree, judge it, format the written files, and commit the set with the
   kind's row in [Results](#results) and the places that carry its verdict:

   ```bash
   live=source_worker/tests/fixtures/person_listing/notion/live
   python source_worker/qualification/record_person_listing.py neutralize /tmp/person-listing --out "$live"
   python source_worker/qualification/record_person_listing.py judge "$live" --write
   make format
   ```

The recording:

- Walks the endpoints the kind's listing reads: search for pages and for data sources,
  each data source's query, the block children of each page found, with every nested
  block and each synced copy's original as the server's client reads them, the child
  pages and child databases in those blocks, and page reads. A page in the trash is never
  listed, as the server's sync reads it as absent. A child page counts as listed only once
  its own read answers, as the server's sync lists a child page: the block that names it
  is there whether or not the person may open it. A listing that reads another endpoint
  needs this walk extended and a new recording first.
- Writes one file a request, `persons/<name>/<epoch>/<nnnn>.json`: the method, path,
  query and a POST's body, and the answer's status and body. No header is recorded.
- Sends requests one at a time at the store's documented rate, with the API version the
  server's client sends, and at most 5,000 a person and epoch. A 429, a 5xx, a timeout or
  a dropped connection is asked again three times after the store's `Retry-After`, then
  the run stops, so a transient answer never drops an item and is never read as a
  refusal. A 403 or 404 on a read after search is recorded and the object skipped, and a
  synced copy whose original answers 403 or 404 is marked unreadable. A 403 or 404 on a
  later page of a listing stops the run, so what the earlier pages listed is never
  dropped. A listing whose next cursor is one it already followed stops the run too.
- Leaves a stopped run's `persons/<name>/<epoch>/` directories in place and refuses to
  record that epoch into them again, naming each one to remove. The ground truth is
  copied only after every e0 walk ends, so a stopped e0 run leaves none and an e1 run
  into that directory is refused: remove its `persons/<name>/e0/` directories, or record
  e0 into a fresh directory. A stopped e1 run needs only `persons/<name>/e1/` removed.
- Compares an item's properties, parent and trash flag and its blocks as nested. Cursors
  and request ids do not count; a property's own `has_more`, a cut relation, does. `judge`
  prints the paths at which two persons' content differs, never the values.

`neutralize` rewrites the whole tree, ground truth included, with one map held in memory:
each id becomes the same neutral id in every file, each address `user-<n>@example.test`
and each user's name `user-<n>`, in the user's own record and in the text of a mention of
them. Avatars are dropped. A page's, database's or data source's own URL points at its
neutral id on `pages.example.test`, and every other link at a neutral link there, one for
each distinct value: a URL property's value, the `href` of a mention or of a text link
(which repeats the link's URL, and takes the same neutral link) and every other `*_url`.
External file links point at `files.example.test`, and a signed file URL, which differs
per request, is blanked with its expiry. Text is kept. Nothing is written while a value
still holds an id the map did not produce, an address outside `example.test`, a user's
name as a word in any case, a signed URL query or an expiry, or when the directory holds
no `ground_truth.json`.

`judge` replays each person's epochs through the same walk and fetches. A request with no
recorded exchange stops it with exit code 2, never an answer of 404. It exits 0 when the
set is proven and 1 when it failed; `--json` prints the verdict as `verdict.json` holds it,
and `--write` writes that file into the set.

The synthetic sets under `source_worker/tests/fixtures/person_listing/notion/` seed each
outcome (`meets`, `composed`, `exposed`, `denied`, `revoked_listed`, `revoked_opened`,
`differs`). Each is the neutralized recording of a workspace that
`source_worker/tests/page_store.py` builds: the worker's tests record each workspace again
and compare it with its set, and replay every committed set to its `verdict.json`. When
the walk changes, `LOOM_UPDATE_PERSON_LISTING_SETS=1` records the synthetic sets again.
They prove the probes, never a kind.

### Results

A kind's row changes only through a recorded run, committed with its set. A kind that
proves `document_permissions` reads each item's own access list and is not probed.

| Kind     | Result  | Enumeration | Set |
| -------- | ------- | ----------- | --- |
| `notion` | not run | —           | —   |

A result reads `proven`, `failed: <probe> (<rule>)` or `not run`, and enumeration
`complete` or `incomplete` for a proven result, else `—`. The change that commits a
kind's live set also sets the three places that carry its verdict: the kind's entry in
`NATIVE_PERSON_LISTING`, the word in its `NATIVE_WORDS` when proven, and its capability
cell (`Y` when proven, `N` when failed). `tests/unit/test_native_person_listing.py`
fails until the row and those three agree with `live/verdict.json`.

### The proof of person listing

One answer says whether a source or a native kind proved `person_listing`
(`source_contract.PersonListingProof`): `proven`, the `reason` it is not, the `probe` a
failure names and, when proven, `enumeration_complete`, which a missing flag reads as
false.

- `source_contract.person_listing_of(caps)` reads it from a source's words: proven with
  its flag; else the word's reason, such as `no_report`, `other_digest`, `live_pending`,
  `not_claimed`, `failed:transient_open` or `failed:<probe>:<rule>`, which also gives
  the probe; and `not_declared` for a word the spec does not declare.
- `conformance.kind_person_listing(kind)` answers for a native kind before any source of
  it exists, from its committed live verdict (`native_proof.NATIVE_PERSON_LISTING`). A
  kind with no live set reads `no_release_proof`.
- `conformance.person_listing_proof(src, detail)` answers for a source: a native source
  as its kind does, so a failed verdict, which leaves the word undeclared, still names its
  probe; a worker source from the report its sync state holds. Only a report says which
  words a spec declares, so a worker source with none reads `no_report` and one whose
  report this build cannot parse reads `unreadable`.

A native kind's word is proven by that verdict, with no run time, never by
`NATIVE_PROVEN`: the CI adapters replay one credential, which cannot show what each
person may open. A kind's spec digest covers its verdict, so a release that changes it is
another spec.

## Source entry points

- `server/knowledge/domain/source_contract.py`: `Word`, `WORDS`, `WORKER_WORDS`,
  `parse_report`, `capabilities_from`, `Capabilities`, `Terms`, `tighter_terms`,
  `looser_terms`, `LagBounds`, `default_bounds`, `tighter_bounds`, `clamp_deletion`, `DataSet`,
  `Contract`, `NATIVE_WORDS`, `PARTIAL_WORDS`, `FRESHNESS_TARGET_S`, `NAMESPACE_COPIES`,
  `ACCESS_WORDS`, `PERSON_LISTING_PROBES`, `PersonListingProof`, `person_listing_from`,
  `person_listing_of`.
- `server/knowledge/domain/modes.py`: `Rung`, `ORDER`, `rung_key`, `REQUIRES`, `required`,
  `held`, `provable`, `capability_ceiling`, `terms_ceiling`, `mode_for`, `mode`, `check_choice`,
  `quality_tier`, `clock_state`, `deletion_incident`.
- `server/cli/knowledge_source.py` (`_show_capabilities`): the worker words in order.
- `source_worker/loom_source_worker/person_listing.py`: `GroundTruth`,
  `PersonObservation`, `Verdict`, `TruthRefused`, `judge`, `PERSONS_MAX`, `IDS_MAX`.
- `source_worker/qualification/record_person_listing.py`: `record`, `neutralize`,
  `judge_set`, `walk`, `Replay`, `content_digest`.
- `server/knowledge/app/catalog_stats.py`: `bounds_for`, `clocks_of`, `refresh`; and
  `server/knowledge/app/catalog.py`: the card's mode and clocks.
- `server/knowledge/app/conformance.py`: `qualify_due`, `recorded`, `spec_digest`,
  `qualified`, `shown`, `contract_recorded`, `contract_for`, `person_listing_proof`,
  `kind_person_listing`, `PERSON_LISTING_MIGRATION`;
  `server/knowledge/domain/native_proof.py`: `NATIVE_PROVEN`, `NATIVE_PERSON_LISTING`,
  `native_digest`.
- `server/knowledge/domain/contract_choice.py`: `validate_change`, `card_contract`,
  `columns_of`, `effective_bounds`, `effective_terms`, `within_bound`;
  `server/knowledge/app/contract_admin.py` (`changes`),
  `server/knowledge/app/contract_view.py` (`view`, `views`, `card_mode`) and
  `server/knowledge/api/models_contract.py`.
- `source_worker/loom_source_worker/conformance/`: `spec.Conformance`, `spec.Contract`,
  `fixtures.load_fixtures`, `fixtures.fixtures_digest`, `fixtures.PersonListingExpect`,
  `fake_upstream.Recorded`, `fake_loom.MemoryLoom`, `criteria.CRITERIA`, `watermark.STEPS`,
  `harness.qualify`, `harness.served`, `mcp_suite.run_suite`, `mcp_relay.relay`, and the
  `qualify` command (`cli.py`).

## Invariants

- A word is proven only by a live report for the source's current spec digest, or for
  a native kind by its release; a declared word alone proves nothing.
- A link resolves through a spec's link pattern only while the stored report of the
  assigned digest holds a passed check of it.
- A revision of a spec becomes the assigned spec only through an approval its own live
  report allows.
- A transient upstream failure never reads as a removal
  (`tests/unit/test_transient_never_gone.py`).
- The computed mode ranks at or below each of the three ceilings and sits on a provable
  rung.
- An admin tightens terms and bounds and never loosens them.
- Mode advice never goes above the lower of the capability and terms ceilings, and a
  mode moves only by an admin's update.
- A clock whose evidence cannot be read is past its bound.
- A person listing result comes from `judge` over recorded walks against a ground truth
  written apart from any listing, and a transient answer or a missing recording never
  reads as a refusal.
- A rung that keeps copies needs the word of the source's `access`, and none is provable
  over an `access` the build does not know.
- A native kind proves `person_listing` only by its committed live verdict
  (`tests/unit/test_native_person_listing.py`).
- `WORKER_WORDS` equals the fields of `WorkerCapabilitiesOutput`, `WorkerCapabilityWords`
  and the worker's `CapabilityReport`, in order (`tests/unit/test_source_contract.py`).

## Related

- [Document sources](document-sources.md)
- [Worker boundary: what a server supports](mcp-source-worker-boundary.md#what-a-server-supports)
- [Source governance](source-governance.md)
- [Source cards](../features/knowledge.md#source-cards): an admin's description, tags and
  authority grade of a source, and the lint that checks them
