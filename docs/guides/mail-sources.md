# Mail sources and the personal-mailbox guard

A mail source is a source assigned to a worker subject with the shape `email_thread`. It
names the mailboxes and list archives it reads, each one email address, and a thread is
one document. Loom reads a shared, group, list or resource mailbox and refuses any mailbox
that is or was a person's. Each mailbox is decided again at registration, at every change
of the source's mail fields and at every pass. At a pass the claim names each mailbox the
guard does not admit as withheld and counts each refused one, such as the mailbox of a
person found after the source was registered, and no thread of it is stored: the mailbox
stops syncing and keeps the threads it holds ([Threads](#threads)). Each thread is read
by its mailbox's delegates or members ([Who reads a thread](#who-reads-a-thread)), a
message from outside the organization keeps its body only where the provider's terms allow
it ([Senders](#senders)), and the source's card says how long copies are kept
([Terms](#terms)).

## Register a mail source

A namespace admin registers it with `knowledge.source.worker_assign`, sending `shape:
"email_thread"` and `mailboxes`. In the dashboard: **Add a source**, then **A worker
subject's connection**, then **What the source reads: Mailbox or list archive**. From the
command line:

```bash
loom knowledge source assign --namespace support --name help-desk \
  --worker-subject sa:mail-worker --reader mail_threads --ref help-1 --generation 1 \
  --profile-digest <digest> --selection selected --item inbox \
  --shape email_thread --mailbox help@example.com --mailbox news@example.com
```

A source names 1 to `LOOM_KNOWLEDGE_MAIL_MAILBOXES_PER_SOURCE_MAX` mailboxes (50 by
default). `knowledge.source.update` changes them as card fields, given alone or with other
card fields: `--mailbox` given again replaces the stored list, and the attestation of a
mailbox the new list drops is withdrawn. An update that sends mail fields to a source with
no shape is refused 422 `BAD_CONFIG` (`mail_shape`). Every mail field is taken only once
every live process reads mail sources: until then the call answers 503 `OVERLOADED`
(`rollout_incomplete`, `retry_after_s` 30) and writes nothing.

The preview, `knowledge.source.worker_assign_preview`, answers each mailbox's verdict and
writes nothing. The assignment and the update answer `mailboxes` with each mailbox's
verdict decided at the call; only a pass's last commit stores one. An update narrowed to
an audience leaves `mailboxes` out. `knowledge.source.list` and `knowledge.source.inspect`
show the mailboxes to a namespace admin, decided on the evidence the server holds.

## The rules

Each mailbox is decided by the first rule that holds:

| Rule                       | Verdict | Refusal `reason`           | What changes it                                                   |
| -------------------------- | ------- | -------------------------- | ----------------------------------------------------------------- |
| `person_stores_unread`     | refused | `person_stores_unread`     | The next pass reads every store of people's addresses             |
| `person_address`           | refused | `personal_mailbox`         | Use an address no person holds or held                            |
| `mailbox_unmapped`         | pending | —                          | Add the mailbox to the worker's mapping                           |
| `mailbox_pending`          | pending | —                          | The worker's next pass reports its evidence                       |
| `user_mailbox`             | refused | `personal_mailbox`         | Read a shared, group, list or resource mailbox                    |
| `converted_mailbox`        | refused | `personal_mailbox`         | Read a mailbox that was never a user mailbox                      |
| `credential_too_wide`      | refused | `credential_too_wide`      | Scope the credential to the named mailboxes, or acknowledge it    |
| `mailbox_evidence_missing` | refused | `mailbox_evidence_missing` | Map the mailbox's type, or have a person admin attest its purpose |

- **`person_address`.** Every form of the address, lower-cased and without a `+tag`
  sub-address, is looked up in each store that holds or held a person's address: the
  provisioning (SCIM) users in any state, deleted ones included; the account registry's
  sign-in handles in any state, its verified emails, and the handle and email a released
  account keeps; the org identity source's people in any state; the alias rows in any
  state; the address history; and the erasure keep-out entries of an erased person. No
  attestation and no acknowledgement admits such a mailbox. An account with a sign-in
  email changes its handle and email only by a release, which keeps both, so an address
  such an account held stays refused. A handle that an account with no sign-in email
  loses, by a release or by a new owner, is not kept.
- **`person_stores_unread`.** When one of those stores cannot be read, the assignment,
  its preview and the update answer 503 `OVERLOADED` (`person_stores_unread`,
  `retry_after_s` 5) and write nothing. A claim refuses every mailbox as not checked,
  names each one withheld and counts it, and the source's mailboxes show "Not checked: a
  store of people's addresses could not be read; the next pass checks again" until a pass
  reads every store. Nothing is admitted on a partial read.
- **`credential_too_wide`.** A credential that reaches more than the named mailboxes is
  always refused. One whose reach cannot be checked (the provider cannot scope it, or the
  mapping reports no scope) is refused until a person admin acknowledges it; the mailboxes
  are then read and shown as `credential_scope_verified: false`, "Credential scope
  unverified".
- **`mailbox_evidence_missing`.** A mailbox the directory reports no type for is read only
  with a person admin's attestation of its purpose and its owning team.

A pending mailbox is stored, and every claim names it withheld until its evidence admits
it. A refused one stops the call: the answer is 422 `VALIDATION_FAILED` with the first
refused mailbox's `reason`, and `mailboxes` names each refused mailbox's address, rule and
text, never whose address matched. An update narrowed to an audience names the refused
mailboxes among those its call sent, with the `reason` of the first of them; when it sent
none of them the answer's `reason` is `mailboxes`, and it names no mailbox. At a pass a
mailbox refused since its registration is named withheld: the worker sends none of its
threads, a put of one is refused, and the threads already kept stay as they are until an
admin removes them. The card shows the mailbox with its rule's line.

## Evidence from the worker

The worker's mapping names the mailboxes and how each one's evidence is read, in its
`mailboxes` block ([version 2](../architecture/source-mapping.md#version-2)): one tool
call a mailbox, whose `mailbox` placeholder is the address, and the paths and tables that
read the mailbox's type, whether it was converted from a user mailbox and what the
credential reaches. A type or scope no table names reads as unreported: a mailbox of
unreported type is read only with an attestation (`mailbox_evidence_missing`), and one of
unreported scope only with the acknowledgement (`credential_too_wide`). A converted value
`converted_from_user` does not name reads as not converted.

```json
"mailboxes": {
  "addresses": ["help@example.com", "news@example.com"],
  "call": {"tool": "get-mailbox", "definition_sha256": "<digest>",
           "arguments": {"address": {"$value": "mailbox"}}},
  "result": "json_text",
  "type_path": "$.kind",
  "types": {"team_shared": "shared", "team_group": "group", "person": "user"},
  "converted_path": "$.converted_from",
  "converted_from_user": ["person"],
  "scope_path": "$.credential_reach",
  "scopes": {"named": "mailboxes", "tenant": "wider", "none": "unscoped"},
  "members_path": "$.delegates",
  "member_address_path": "$.email"
}
```

`members_path` names where the same result lists the mailbox's delegates (a shared
mailbox) or members (a group or a list), and `member_address_path` where each entry holds
its address, the entry itself when left out. A listing with an entry that is no address,
such as a nested group, and a mapping with no `members_path`, are incomplete: the worker
reports the mailbox's members as unknown and sends none of its threads to a mirrored
source ([Who reads a thread](#who-reads-a-thread)).

A claim names each mailbox with why it is withheld (`withheld`: `""` for one the pass
reads, `mailbox_pending`, `mailbox_unmapped` or `mailbox_refused:<rule>`), once the server
lists `mail_sources` among its `server_features`. The worker reads the evidence of every
mailbox the mapping names at every pass, withheld or not, so a pending mailbox's evidence
arrives, and sends no thread from a mailbox the claim withholds. The turn's last commit
reports the evidence
(`mailbox_evidence`). A mapped reader whose mapping has no `mailboxes` block reports none
of them, so each is `mailbox_unmapped`. A table profile and a push session read no
directory: each reports every mailbox the claim names with no type and no credential
reach, so the guard admits one only once a person holding admin on the namespace
acknowledges the credential and attests the mailbox
([Attestations and the acknowledgement](#attestations-and-the-acknowledgement)); until
then it is withheld `mailbox_refused:credential_too_wide`, then
`mailbox_refused:mailbox_evidence_missing`. A push session reports them on its last
commit, so its threads are taken from the session after. An evidence
read that fails for every mailbox at once (a timeout, a rate limit, a tool whose
definition changed) ends the turn with its error before any document is read, and the
server keeps the evidence it holds. A turn that ends `access_revoked` stores no evidence:
the server keeps what it holds. A mailbox the report leaves out is
`mailbox_unmapped`; one whose read failed (`failed`) keeps the evidence the server holds.
A mailbox's evidence and verdict are kept in the source's sync state, never a person's
address. When that commit could not read every person store, the state says so, and list
and inspect show each mailbox not checked (`person_stores_unread`) until a commit reads
them all.

## Threads

A thread is one document, sent as an email thread's record: the mailbox it was read from,
the conversation id and the messages ([the record](document-worker-as-a-service.md#an-email-threads-record)).
A mapped worker reads it through its mapping's `fetch.thread` block, a table profile from
a row whose body column holds the messages, and a push session takes it as
`shape="email_thread"`. Loom composes each thread with the mail composer: a turn per
message, quoted history and signatures left out, automated mail left out and counted, and
a long thread continued in parts, each citing the part before it.

Each sender and visible recipient is a participant of the thread's turn map by email, so a
person erasure by address takes their messages' words, their name and address on the
thread's head line, and, when the mailbox turns out to be theirs, the copy's `mailbox`
([speaker erasure](../architecture/speaker-erasure.md)). A copy holds the `mailbox` only
when a participant has that address, and a later part of a long thread is by the sender
of its own first message, so no copy names a person its turn map does not. A thread that
reached the mailbox only by Bcc, a redirect, or a group or alias that includes it holds no
`mailbox` on any part.

Each put checks the thread's mailbox before anything of it is composed, as the claim
decides it, on the evidence the source holds and on the person stores read again: a
thread from a mailbox the source does not name answers `mailbox_refused` with the rule
`mailbox_unnamed`, and one from a pending or refused mailbox with that mailbox's rule.
Nothing of it is written or logged, and the turn counts it `mailbox_refused`, which the
source's pass history adds to the pass's withheld documents. So a put that races the pass
that refuses its mailbox is refused too. A thread is taken only once
every live process composes email threads: until then the claim does not list
`email_thread_put`, the worker counts each thread `withheld_n1`, and a put of one answers
503 `OVERLOADED` (`rollout_incomplete`).

The metric `loom.knowledge.mail_threads` counts each thread put, and each `put_batch`
entry of one, by `outcome`: `written`, `unchanged`, `mailbox_refused`, `invalid_format`
or another put status. A put answered with an error, such as the 503 before every live
process composes email threads, counts none, nor does an entry that answers `failed` or
`not_attempted`. It names no mailbox, org or namespace.

## Who reads a thread

A new mail source assigned with no `access` is mirrored: each thread is read by its mailbox's
delegates or members, as its access list names them, and by nobody else in the namespace.
A deployment that stores no mirrored source refuses such an assignment 422 `BAD_CONFIG`
(`mirrored_sources_off`), as it refuses any mirrored source. One assigned
`access: namespace` is read by every reader of the namespace, and since that widens who
reads it, it is confirmed as a switch to the namespace is: the assignment is refused 409
`PRECONDITION_FAILED` (`preview_required`) until it sends the `preview_sha256` its
preview answered with the namespace's `readers`. So is an assigned source every reader of
the namespace reads that an assignment makes a mail source, sent `shape: email_thread`
with `access: namespace` or with `access` left out, which keeps the access it holds; send
`access: mirrored` with the shape to have its threads read per thread instead. The hash
covers what the preview showed: the worker subject, the spec digest, the mailboxes and the
sender fields, with the namespace's live grants. `loom knowledge source assign` shows that
preview, the people who then read the threads through grants on the namespace and the
collections above it, and the command that confirms it, every option it was given
included; the dashboard's review says so and its save sends the hash. A source carrying
mail that every reader of the namespace reads also takes the acknowledgement of what it
exposes and who reads it
([a collection-wide copy of per-item content](../architecture/document-sources.md#a-collection-wide-copy-of-per-item-content)):
the same preview answers its `ack_hash`, which the assignment sends as
`collection_wide_ack` beside `preview_sha256`. What it exposes is its mailboxes: each
root has `kind` `mailbox`, `members`, the size of the list its worker last reported as
complete (null before one), and `items`, the threads the source holds from it (null while
the source is being added or its threads are read per thread). A thread that names none of
the mailboxes, such as one received only by Bcc or through an alias, is counted in `other`,
and `counted` holds every thread. The hash binds the mailboxes, not the counts, so an
assignment or a card edit that adds a mailbox asks for the acknowledgement again: a
person's assignment without the new hash is refused, and a bot's assignment or a card edit
stores the source withheld, so no reader reads its threads until a person renews the
acknowledgement from the source card. Until every live process runs the build that keeps
acknowledgements, either stores the source due with no deadline instead and drops the
acknowledgement it outgrew ([the grace period of a due
source](../features/knowledge.md#the-grace-period-of-a-due-source)). Either way the
answer says so: the assignment's `applied`, or the card edit's `knowledge.source.update`
answer's `applied`, has an entry `collection_wide_ack` with reason `acknowledgement_due`.

The worker lists each mailbox's members at every pass, from the same call that reads its
evidence, and sends the list with every put of one of its threads, as the thread's access
list. The pass's last commit reports, for each mailbox, only the list's SHA-256 (over the
addresses lower-cased, distinct and sorted, joined by newlines), its size and whether the
listing was complete (`mailbox_members`); the source's sync state keeps those and the time,
never an address. The server writes a thread only when its list hashes to its mailbox's
latest report, when that listing was complete, so every thread written since that report
carries the same list.
The worker sends a thread only when it changed upstream or its list is due, at its first
pass once the list is older than half the source's `permission_lag_bound_s`, so a thread
that did not change keeps the list it was written with until then. A put is otherwise
answered, in this order, and writes nothing:

| Put status                | When                                                                                                                   |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `access_missing`          | The put carries no list                                                                                                |
| `acl_too_large`           | The list holds more than `LOOM_KNOWLEDGE_SOURCE_ACL_MAX_ENTRIES` entries; make the source read by every reader instead |
| `mailbox_members_unknown` | The mailbox has no report yet, or its last listing was not complete                                                    |
| `access_mismatch`         | The list names a group, a domain or anyone, or its addresses hash otherwise than the report                            |

The first two are answered as the list is read, before the thread's record is; the member
check runs once its mailbox is admitted. A worker whose own listing of a mailbox was not
complete sends none of its threads, and counts each `mailbox_members_unknown`, the answer
its report earns them. While the server cannot read which release the live processes run,
which decides whether the check applies, a put of a mirrored source's turn whose claim
listed `mail_members` answers 503 `BACKEND_UNAVAILABLE` (`fleet_unread`,
`retry_after_s` 5) and writes nothing, rather than write a thread unchecked.

A mapped worker reads the members through its mapping's `members_path`. A table or push
profile reads neither a mailbox's evidence nor its members, so each of its mailboxes stays
`mailbox_pending` and none of its threads is stored, whatever its `access`
([Evidence from the worker](#evidence-from-the-worker)).

Nothing is truncated. When a delegate is removed upstream, the next pass reports the new
list and sends each thread that changed or whose list is due with it; a thread that did
neither keeps the old list until its list comes due, half the source's
`permission_lag_bound_s` after the list was read, and is sent with the new one at the
first pass after that. A thread checked against the report before the change answers
`access_mismatch`, keeps its stored list and is sent again at the pass after, since the
refused put left its held copy as it was: its revision still differs, or its list is
still due. These checks hold once every live process runs the release that added them:
until then the claim does not list `mail_terms` among its `server_features`, and the
worker sends no member report. They hold only for a turn whose claim listed `mail_members`
among its `features`, as a worker of that release does. A worker of an earlier release
reports no member and knows none of these statuses, so a thread it sends with the list its
mapping reads is written with that list unchecked, and one whose list is past the cap
answers `access_missing`, until the worker is upgraded.

## Senders

Four card fields say what a thread keeps of each message by its sender. `assign` and
`update` take them, and each is taken only once every live process reads them: until then
a call that sends one answers 503 `OVERLOADED` (`rollout_incomplete`).

| Field               | Values                              | Default   | What it does                                                                                |
| ------------------- | ----------------------------------- | --------- | ------------------------------------------------------------------------------------------- |
| `external_senders`  | `include`, `omit_bodies`, `exclude` | `include` | A sender outside the org's verified domains: kept, kept as a turn with no body, or left out |
| `sender_exclusions` | up to 500 addresses or `@domain`s   | none      | Their messages are left out; a list replaces the stored one and `[]` clears it              |
| `automated_senders` | `include`, `exclude`                | `exclude` | Auto-replies, delivery reports, mail from a no-reply address and bulk mail nobody answered  |
| `attachment_names`  | `on`, `off`                         | `on`      | List attachment names and sizes in each message's turn; content is never read.              |

`knowledge.source.list` and `knowledge.source.inspect` answer the four fields as stored to
a namespace admin, so an update that adds or removes one exclusion sends the list it read
with that change.

A change to a sender field, or to terms that stop allowing outside bodies, reaches a
stored thread when the thread is next written; nothing sends every thread again. A
mirrored source's worker sends each thread again when it reads the thread's list again,
at its first pass once that list is older than half the source's
`permission_lag_bound_s`. On a source every reader of the namespace reads, a thread is
written again only when it changes upstream, so it keeps an excluded sender's text, or
outside bodies the terms no longer allow, until then.

An outside sender's body is kept only when the terms in force say `outside_bodies: allow`
([Terms](#terms)): under `include`, a message of theirs otherwise keeps its sender, time
and link with no body, and `external_senders_effective` on the source's answers says
`omit_bodies`. A worker's spec states `outside_bodies: allow` in its contract's terms for
outside senders' bodies to be stored. Until the worker's first done commit stores its
declared contract, no outside body is stored. The org's verified domains
([verified domains](../operations/sso.md#verified-domains)) mark who is inside, so a
deployment that runs no cell router, which verifies no domain, reads every sender as
outside: there `include` keeps no outside body unless the terms allow it, and `exclude`
leaves every message out. While a router does not answer for the domains, a put of a
thread answers 503 `BACKEND_UNAVAILABLE` (`mail_domains_unread`, `retry_after_s` 30, the
time the failure is kept) and writes nothing, and the worker sends the thread again.
An exclusion and a verified domain match a sender's domain in either spelling, its
Unicode form or its IDNA A-label (`xn--`), with no trailing dot, and an exclusion that
names no such domain is refused 422 `BAD_CONFIG` (`sender_exclusions`).
A thread's first part counts the messages left out for an outside sender
(`external_left_out`) and for an exclusion (`excluded_left_out`); a reply keeps none of
the text it quotes of a message left out. Attachment content is never read or stored,
so it is never searchable.

```bash
loom knowledge source update --namespace support --name help-desk \
  --external-senders omit_bodies --sender-exclusion @example.org --attachment-names off
```

## Terms

A worker's spec declares the provider's terms in its contract
([source contracts](../architecture/source-contract.md)), and an admin's `terms` on the
card can only tighten them. For a mail source, terms that bound copies make the source
rolling. Loom derives nothing again itself, since the worker holds the content: a copy
past the window is purged, with the decisions an `access: namespace` source mined from it,
with no call to the provider, and is written again when the worker next sends its thread,
which for a source that lists only changed threads is its next full listing. A mirrored
source mines no decisions while its terms bound its copies: `mine_decisions: true` is
refused 422 `BAD_CONFIG`, at an assignment and its preview too, and the source's mining
view names why in `not_mined`. The decisions it mined into the namespace's mirror before
its terms bound its copies are purged with the window too: the rolling sweep stamps them
there, and the decision cascade purges them. A thread put unchanged once its copy is past
the window's re-derive age is written anew and embedded again, so a thread the worker
keeps sending is not purged. A put whose text changed is embedded again too, and one
that changes only the thread's revision or list keeps when its copy was derived and its
vectors, so no vector outlives the copy it was derived from.

`knowledge.source.list`, `knowledge.source.inspect`, the assignment and its preview answer
the line the card shows for the terms, `mail_terms_line`, of the source's `access` as the
call leaves it; the dashboard, the card and `loom knowledge source inspect` print it
unchanged:

| Access    | Declared terms | The admin's terms | Line                                                                                      |
| --------- | -------------- | ----------------- | ----------------------------------------------------------------------------------------- |
| either    | not yet stored | none              | Terms: known after the worker's first pass                                                |
| either    | not yet stored | 7 days            | At most 7 days (your limit); the provider's terms are known after the worker's first pass |
| namespace | 7 days         | none              | Copies kept 7 days under the provider's terms; mined decisions purge with them            |
| namespace | 30 days        | 7 days            | Copies kept 7 days (your limit); mined decisions purge with them                          |
| mirrored  | 7 days         | none              | Copies kept 7 days under the provider's terms; no decisions are mined from them           |
| mirrored  | 30 days        | 7 days            | Copies kept 7 days (your limit); no decisions are mined from them                         |
| either    | copies allowed | none              | No terms limit                                                                            |

Terms that allow no copy read "No copies kept under the provider's terms", or "No copies
kept (your limit)". Once declared terms are stored, a second sentence follows unless the
terms in force allow outside senders' bodies: "Outside senders' bodies are not stored under
the provider's terms" when the spec says `outside_bodies: deny`, "Outside senders' bodies
are not stored (your limit)" when the admin's terms deny what the spec allows, and a
sentence that the spec does not say the provider's terms allow them when it states
neither. Before then, the "(your limit)" sentence follows when the admin's terms say
`outside_bodies: deny`.

## Attestations and the acknowledgement

Only a person holding admin on the namespace attests a mailbox or acknowledges a wide
credential, over HTTP: with the command line, `loom knowledge source assign` for a new
source and `loom knowledge source update` for a registered one, which take the same flags,
or, for a source the dashboard's **Add a source** registers, in that dialog.
`loom knowledge source assign` and `update` ask at the terminal before they send an
attestation, a withdrawal or the acknowledgement, as `loom call` does, since a shell an
agent runs can hold the person's `loom login` session; without a terminal they send
nothing and exit 2.

```bash
loom knowledge source update --namespace support --name help-desk \
  --attest-mailbox help@example.com "Support queue" "Support team"
loom knowledge source update --namespace support --name help-desk \
  --withdraw-attestation help@example.com
loom knowledge source update --namespace support --name help-desk \
  --acknowledge-wide-credential
```

An agent, a service token and any call over MCP get 403 `AUTH_INSUFFICIENT` (`person_only`,
`refused_action: "mailbox_attestation"`) before anything is read. An attestation sent for
one address keeps the others; `{address, withdraw: true}` withdraws one and `[]` withdraws
all, and one sent again with the same purpose and owner changes nothing. Each attestation
added and the acknowledgement given are recorded in the governance journal as
`mailbox_attestations` records (`widening`) after the card is written; each withdrawal is
recorded (`restrictive`) before it. A record holds the address's org-salted hash, never
the address, with the attestation's purpose and owner in clear, and names the admin who
acted only as its actor, which the journal seals. The card keeps each attestation's
purpose, owner and time, never who gave it.

## Uploading mail

An exported `.eml` or `.mbox` file becomes one document per thread in two steps:
`POST /v1/knowledge.upload`, or the SDK's `knowledge.upload`, stores the file, and
`knowledge.ingest` with its `upload_id` threads it ([mail
uploads](../features/knowledge.md#mail-uploads)). For a mailbox of a mail source, a
namespace admin sends the mailbox and the source's name:

```bash
loom call knowledge.ingest --namespace support upload_id=<upload_id> \
  source_uri=mail/help-2026.mbox mailbox=help@example.com mail_source=help-desk
```

- `source_uri` names the upload: each thread's address is under it, so uploading the file
  again under the same `source_uri` rewrites the same threads, and a thread that did not
  change answers `unchanged`. A thread is composed before its write says so: a job that
  waits for its source or is tried again composes the threads it already wrote again when
  it resumes, and reads their bodies sent only as HTML through the extractor again.
- An upload for a mailbox writes the threads as the source's own copies, under the
  mailbox's rules ([The rules](#the-rules), [Senders](#senders), [Terms](#terms)), so
  only a namespace admin sends one: anyone else is refused 403. On a mirrored source each
  thread takes the list of the mailbox's newest copy, so the upload waits for the
  source's next sync of the mailbox when its members changed or nothing of it is synced
  yet, and for a worker that reports members (`mail_members`): the job fails
  `mailbox_members_unknown` and writes nothing. The end of each turn of the source sends
  an uploaded copy the list its worker read for the mailbox when the copy's list names
  other members or is older than half the source's `permission_lag_bound_s`, as the
  worker sends its own threads: those off the members first, then the oldest, a page at
  a turn. A mailbox whose members are unchanged and whose uploaded lists are not yet due
  is not read. Once the card stops naming a mailbox, its uploaded copies keep the list
  they hold, so past the bound a read leaves them out (`acl_stale`) and the source's
  `access_stale` counts them. While the source is withheld for an acknowledgement it
  lacks ([the acknowledgement](#attestations-and-the-acknowledgement)), including once its
  deadline passes while the job runs, the job waits and writes nothing more. A mailbox
  the guard no longer admits fails it `mailbox_refused`. A
  thread the source's exclusion list names is not written (`excluded` in the job's
  coverage), nor one its retention or first-run window keeps out (`retention`), and one a
  write refuses is named by the refusal's code, such as `source_address_taken` for a
  member's document at its address. Each copy carries the
  source's actor, as the threads its worker sends do; the audit log names the admin who
  uploaded it, one row for each part, written as soon as the part is stored.
- With `own_mail=true` in place of them, the file is the uploader's own: each thread
  keeps the messages one of their verified addresses sent or received, and it is read
  only by its uploader. A file with no thread of theirs fails `mail_not_own`, and a token
  that acts for no person, such as a service account's, is refused 403 `person_required`.
  A mail file sent with neither, or with both, is refused 422 `mail_owner_needed`.
- A server a release behind does not thread mail: it stores the file as one text document
  every reader of the namespace reads and names `mailbox`, `mail_source` or `own_mail` in
  the answer's `ignored_args`. The SDKs raise their not-applied error for it; cancel that
  job with `knowledge.ingest_cancel`, as the dashboard does.

In the dashboard, **Add document** shows **Who the threads are for** when the file, or a
file of a folder or batch, is mail: **For mailbox**, with a mailbox of the namespace's
mail sources, or **Your own thread**. Only a namespace admin uploads for a mailbox and
is offered the mailboxes, so every other writer uploads their own threads and is told
so; an admin with no mail source is told to add one first. A mailbox applies only to the
mail files added to the namespace itself: when picked folders become collections and hold
mail files, the upload waits until **Your own thread** is picked. A mail file asks for no
title, description or partial box: each thread takes its subject. In **Add a source**,
**Mailbox or list archive** offers **Upload .eml or .mbox files**, which opens
**Add document** on the namespace's first mailbox. The job's coverage counts the threads
written, the threads with no message of the uploader's (`not_own`), those whose every
message is automated mail or from a sender left out (`skipped_automated`), and the
messages sent only as HTML that no extractor read, kept with no body (`html_unread`).
A form that writes one document at one address refuses a mail file before sending it,
and names no mail among the formats it reads: **Replace content** points to
**Add document**, and a repository's **Add a document** to the Library's.

## Your own mail, live

A person's own mailbox is never a source: the guard refuses it. Each person reads their
own mail live instead, through a mapped registration whose search operation reads as
`connected` ([mapped live operations](live-mapped-operations.md)):

```json
{
  "live_ops": [
    {
      "name": "search_mail",
      "description": "The caller's own mail whose text holds the words, newest first.",
      "kind": "search",
      "credential_mode": "connected",
      "call": { "tool": "search_mail", "arguments": { "query": { "$param": "query" } } },
      "result_path": "$.messages",
      "parameters": {
        "type": "object",
        "properties": { "query": { "type": "string", "maxLength": 200 } },
        "required": ["query"],
        "additionalProperties": false
      },
      "golden": { "query": "launch" },
      "columns": [
        { "name": "sender", "path": "$.from" },
        { "name": "subject", "path": "$.subject" },
        { "name": "link", "path": "$.link" }
      ],
      "item": { "id": "link", "title": "subject", "url": "link" }
    }
  ]
}
```

The registration may sit in a person's own collection or be shared with a team: each
caller reads only their own mail, with their own account on the source worker. A call
runs only in the person's own sign-in session or under their personal agent token with
`live_accounts`; another token of theirs, a bot reading for them and a trusted caller
acting for them read `skipped: owner`, and a bot's own token or a person with no account
reads `skipped: identity`, sending nothing
([credential modes](live-mapped-operations.md#credential-modes)). Nothing of an answer is
stored: an answer cut to the reply keeps its rows only for its handle, read back by the
same caller alone, until it expires or the caller is erased.

## What is kept

`loom.person_address_history` keeps the org-salted hash
(`person_hash(org, "email", address)`) of each address a provisioning write dropped from a
user row (a changed or removed entry), with when it was first and last seen, so a mailbox
stays refused after its address left the row. A user erasure records there the address
of each alias row of the person's it deletes, in any state, before the delete, and writes
the person's sign-in spellings `erased` in the org identity source, so an erased person's
addresses stay refused. The history holds no address, but anyone who can read it can
confirm a guessed address. A user erasure leaves it, as it leaves the keep-out entries;
the org's deletion removes it. An instance export leaves it behind and counts each org's
addresses ([consolidation](../operations/consolidation.md#what-moves)).

The provisioning user row in `loom.scim_users` keeps its email and every address it still
holds, in any state, and the guard reads them there. A SCIM `DELETE` deactivates the user
first, then records each address of its `emails` list in the history and clears the list;
the email stays. A record that fails answers 503 and leaves the list on the row, where the
guard still reads it, and the provider's retried `DELETE` clears it.

The metric `loom.knowledge.mail_mailboxes_refused` counts, at each claim, each mailbox the
claim withholds as refused, by `rule`: a mailbox refused for several passes counts once a
pass.
