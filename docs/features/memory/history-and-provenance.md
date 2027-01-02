---
description: Read earlier versions of a memory, see who wrote the value each version holds, and trace extracted facts to the turns that support them.
seo:
  title: Agent memory history and provenance
---

# History and provenance

Every write to memory makes a new version; nothing is edited in place. Versions are kept
in an append-only mirror, so a fact's history survives background merges. Each row
records who wrote its value and how it entered memory, derived rows record their sources,
and a person can attest that a row is true. How the version mirror works is in
[memory architecture](../../architecture/memory-architecture.md).

![A memory's provenance and version history in the dashboard](../../images/dashboard-memory-detail.png)

## Operations

### Using retrieved guidance

On a maintained result, `use_guidance.next_step` tells the reader what it can do with
the served revision. `reasons` lists every applicable reason in precedence order.
Inspect `source_class`, `lifecycle`, `review`, `freshness.source`, `freshness.code`
and `dispute` for the underlying facts. The first applicable rule selects the step.

| Evidence                                                                                             | Next step              |
| ---------------------------------------------------------------------------------------------------- | ---------------------- |
| Diagnostic-only lifecycle, including a quarantined procedure                                         | `inspect_only`         |
| Visible unresolved dispute                                                                           | `clarify_dispute`      |
| Changed or missing source, a source that is not syncing, or changed, unresolved or missing code      | `recheck_source`       |
| Pending review or an attestation covering different content                                          | `obtain_review`        |
| Unavailable required evidence, or a candidate procedure                                              | `validate_lead`        |
| Eligible current content with a matching human attestation and applicable freshness checks satisfied | `follow_if_applicable` |
| Other served claims, including authored claims without review and process-verified claims            | `validate_lead`        |

A procedure's lifecycle is read from its stored body. When the body of the revision a read
serves cannot be read, because reading it fails or a newer revision replaced it after the
row was read, `lifecycle.procedure_status` is `unknown`, which counts as unavailable
required evidence: a quarantined procedure loses `inspect_only` and no procedure reads
`follow_if_applicable`. A body that fails to read is also noted in `degraded`, as
`use_guidance: procedure_state_unknown`.

A memory nobody decided (`stage=undecided`, see
[stage and speaker](extraction.md#stage-and-speaker)) adds `stage_undecided` after the
rules' reasons. It changes no step: the label a printed line carries says the memory is
no rule, and the reader asks the user before acting on it. A decision mined from a source that
no person confirmed adds `discussion_unconfirmed` after it, a decision whose owner or decision
maker no person confirmed `people_unconfirmed`, which a `memory.get` or `memory.get_by_id`
lists only when it serves the people fields or a field of the review and never for a `high`
decision it serves without its value, and a decision with a check flag nobody reviewed
`check_flags_open`; a decision whose document was removed while a person kept it reads
`source_removed` instead of a source recheck
([unconfirmed decisions are leads](../tasks-and-decisions.md#unconfirmed-decisions-are-leads)).

A person or process attests to a content hash. A missing hash gives `unknown`;
a successful read showing no verifier gives `none`. Freshness measures the source
or code the claim describes. A fresh link alone leaves an unreviewed claim a lead.
A reported conflict calls for investigation. When dispute evidence is unavailable,
`dispute` is `unknown`. Optional unknown dispute coverage appears in the reasons.

A document hit's lifecycle and review are not read. Its `freshness.source` says whether
the document's source is syncing, from the sync state `knowledge.search` reads for the
hit's [`synced_from`](../knowledge.md#searching). A hit of `knowledge.search`, a hit of
the knowledge section of `search.query`, a knowledge item of `context.pack` and a
knowledge entry of `memory.stack` carry the same value:

| Document hit                                                                                            | `freshness.source`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A writer's own document (`asserted`)                                                                    | `not_applicable`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| A copy an assigned source's worker uploaded                                                             | `not_syncing` when the source waits for a person (`needs_reconnect`, `blocked`, `revoked`), its last turn failed, or no turn verified it for more than a day. `unchanged` when its last turn ended `ok` or `importing` and verified it within the day. `unknown` when no verified turn was read, or its status is one the build does not know. A source that lists its container whole once per full interval (`selection: listed`, `changed_since: false`) reads `not_syncing` from a day after its last verified turn until its next turn ends without an error: at the default full interval of one day, from when that turn is due until it ends. |
| A copy an MCP worker source keeps                                                                       | `unchanged` when a turn read that resource's text and the copy matched it within the day, `not_syncing` when that is more than a day old, `unknown` when the state records no such read. The source's status is not read. A `snapshot` source reads a resource's text once, and again only on a refresh request, so its copy reads `not_syncing` from a day after that read.                                                                                                                                                                                                                                                                          |
| Any other imported document, a document of class `derived` or `external`, or one with no recorded class | `unknown`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| A copy whose sync state could not be read                                                               | `unknown`; the read answers and `degraded` lists `knowledge: synced_at_unread`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |

`not_syncing` gives `next_step: recheck_source` with the reason `source_recheck_needed`:
the copy may be behind its source. `unchanged` adds the reason `source_unchanged` and
leaves the step to the hit's other facts. `knowledge.search`, the knowledge section of
`search.query`, the knowledge items of `context.pack` and the knowledge entries of
`memory.stack` serve the value. The pack and the stack read it for the passages they
hold: the documents at the addresses of the passages that may be a copy in one read,
then the sync state of those copies' sources, and nothing when no passage is a copy. The
value is derived on each read and stored nowhere.

A definition a read serves says whether another live definition of its namespace holds
one of its names with different text. The definition must be a whole `definition` row
under a `definition/` key in the namespace the read addresses, saved for the whole
namespace; a search hit may also be its governed or shared copy. Its `dispute` reads:

- `unresolved`: another definition of the name says something else and nothing
  separates the two. `next_step` is `clarify_dispute`.
- `none`: no other definition holds its names with different text, or each one that
  does applies to another team, product or period or was recorded as applying too.
- `unknown`: the comparison was not made or could not prove the answer.

When another definition holds one of its names with different text, the guidance also
carries `use_guidance.definition_dispute`:

| Field        | Holds                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `state`      | `suspected`, `alternatives`, `allowed` or `confirmed`, as [`memory.definitions.disputes`](../../concepts/identities-and-namespaces.md#definitions-that-differ) reads it. A definition in several disputes carries the worst of their states.                                                                                                                                                                                                         |
| `names`      | The names in dispute, folded and sorted, at most eight.                                                                                                                                                                                                                                                                                                                                                                                              |
| `applies_to` | What the served definition declares it applies to: its team, product, period (`effective_from`, `effective_to`) and `note`.                                                                                                                                                                                                                                                                                                                          |
| `others`     | At most three other definitions, by key: `memory_key`, `memory_id`, `version`, `content_sha256` (the hash `memory.promote` and `conflicts.resolve` take as an approved hash), `actor` (who wrote it), `term`, `applies_to` and `body`, cut at 600 characters and null when it is not text, when a search that keeps [reviewed rows only](search-and-ask.md#reviewed-rows-only) finds that no person other than its writer attested its current text. |
| `incomplete` | True when more than three other definitions hold the names, a definition or a body was cut or left out (one comparison carries at most twenty bodies, a search that keeps reviewed rows only carries none that only its writer attested, and a stack that leaves `medium` rows out of its recent entries lists no definition labelled `medium`), the namespace holds more definitions than were compared, or a definition changed while it was read. |

The object prefers no definition: a later date does not make one replace another. Each
definition listed in `others` is recorded as a row the read served. A `memory.stack`
answer, and the `memory_stack` section of a `context.pack`, lists rows labelled `medium`
among its recent entries only when the question that seeds it (`seed_query`, or the
pack's `situation` or `query`) asks for a contact detail or a bank account; on any other
stack `others` lists no definition labelled `medium`, and the object reads `incomplete`.

One revision of a definition reads the same `dispute`, step, reason and object on each
of these reads:

| Read                                                                                               | Definitions it compares                                                                                                                                                                                                                            |
| -------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.search`, `memory.ask`, the memory section of `search.query`, a `context.pack` with a query | Its hits. `memory.ask` returns them in `results`, `search.query` in its memory section, and the pack lists the guidance of each hit it printed in `use_guidance`.                                                                                  |
| `memory.for_file`                                                                                  | The rows of the namespace the call names in `namespace`.                                                                                                                                                                                           |
| The lessons a code answer lists for its files                                                      | The rows of the namespace each file's read addresses: the first of the one or two caller namespaces it reads beside the repository's trunk namespace. A lesson served for a branch its links were not checked on keeps its dispute and its object. |
| `memory.stack`, and the `memory_stack` section of a `context.pack`                                 | Its pinned and recent entries. The stack lists the rows saved under the `agent`, `user_id` and `session_id` it is asked for, so it serves a definition saved for the whole namespace only when all three are `-`.                                  |
| A `context.pack` with no query                                                                     | The rows its `memories` section lists.                                                                                                                                                                                                             |

The text three of these reads print for an agent says a disputed definition's dispute as
the `loom_search` text does
([reading the memory section](../unified-search.md#reading-the-memory-section)): the
`rendered` block of `memory.for_file`, the `memory_stack` section of a `context.pack` and
the `memories` section of a pack with no query. A definition whose state is `suspected` or
`confirmed` starts with the `DISPUTED with` lead when the other definition is a row of
the same text or is printed after an earlier row of it; otherwise each definition in
`others` follows it as `- [<other key> by=<writer>] <lead> <text>`, and the first such
line ends with `(every claim: memory.definitions.disputes)`. A row is the other
definition only when it is that definition's memory: a row saved for one agent, user or
session under the same key takes no lead, and the other definition is still printed after
the definition that lists it. `memory.for_file` prints that line indented under the
definition's row, with the other definition's text on one line of at most 220
characters, ending with `…` when it was cut, as a row's own text does.
The two pack sections print it as an item of its own after the definition's item, with
the text whole and its later lines indented under the item, as the later lines of every
stored value are, so no line of a stored value can pass as another definition. The
`memories` section labels the item with its citation,
`- [memory:<namespace>/<other key> by=<writer>]`, as it does with a query. Such an item
is no row of the section, whether or not the listing read the row it names: the
section's citations name it as `memory:<namespace>/<other key>`, it adds no served row
and no `use_guidance` entry, and the read's receipt names the other definition through
the definition's guidance, as it does when the text prints none. The rows of the text are
chosen first, as they are with no dispute, and the other definitions' lines are printed
in the room those rows left of the text's budget (`token_budget`, or the section's
budget). A line that does not fit is left out, and the definition it belongs to then
ends with `(disputed: the definitions of this name may not all be shown in full)`, on
its own line or on the last line printed for its other definitions, as a text does when
the object reads `incomplete`. No row is cut or left out for a dispute: when the rows
left less room than the lead and the note need, the text is longer than its budget by
the rest. A pack cut to its own budget keeps no definition without the items printed
after it for its other definitions: a cut that would fall between them falls before the
definition, as it does for a decision and its check lines, unless the definition's own
line starts with a lead. A definition that reads `none` or `unknown`, and one whose
other definition stands beside it (`alternatives`, `allowed`), prints as it does with no
object. `memory.stack` and the lessons of a code answer serve rows and no text, so they
carry the dispute in `use_guidance` alone.

A definition reads `unknown`, with no object, on every read:

- when it is saved for one agent, user or session, or is a chunk of a row;
- when its row is in another namespace than the one the read addresses: a hit of
  another namespace, a row `memory.for_file` or a file's lessons read from a second
  namespace (`extra_namespaces`, the caller's other namespaces, a taken-up namespace,
  the caller's private notes, a repository's trunk namespace read beside the caller's),
  a pin a pack lists from another namespace, and a private note a pack lists;
- among the lessons a code answer lists for a symbol, which are read across namespaces;
- for a token bounded to one user or session, which is shown no other claim and for
  which no comparison is made;
- on a search with `as_of` or a replayed page;
- when the revision served is not the one that was compared;
- when the namespace holds more definitions than one read compares and the definition
  is in no dispute found;
- when the comparison failed or took longer than its bound: 0.2 seconds, or half of the
  time left to a read that runs under its caller's deadline when that is less (a file's
  lessons in a code answer, the `memory_stack` section and the no-query listing of a
  `context.pack` with `deadline_ms`). The response's `degraded` then names
  `use_guidance: dispute_mark_unread`.

`procedure.match` and `knowledge.search` serve no such definition and compare nothing.
A hit served with another body than its guidance was built on carries no `use_guidance`.

A read that serves no definition saved for the whole of its namespace sends no
statement for the comparison. One that does locates the definitions saved for the whole
namespace, up to `memory_shared_definitions_max` of them, by key, id and version, with
whether each is redacted: about 38 KiB at 500 definitions of 4 KB. A server process
keeps the names it read for them, and reads them again only for a namespace one of whose
definitions was written or redacted since: about 2.1 MiB at that size. Where ClickHouse
is the memory authority it keeps the definitions it compared the same way; under the
[Postgres authority](../../architecture/storage-authority.md) it reads them from Postgres
at every comparison. A process keeps these for 256 namespaces, in memory only, so a
restart or another process reads them once. The decisions recorded for pairs of
definitions are read at every comparison that finds a dispute: two definitions of one
name with different text. Reads of one namespace that run at once in one server process
under one read scope and one label scope share the first locate. On a server too busy to
finish the comparison in its 0.2 seconds the definition reads `unknown`, never `none`.
`pytest tests/integration/test_dispute_mark_search.py -m slow -s` prints, at that size
and at one, two, five and fifty searches at once, how many hits read `unknown` and the
time of each statement.

A search, a `memory.for_file` answer and a `memory.stack` answer each make one
comparison, for all the definitions they serve, beside their other guidance reads or,
in the stack, after its rows are read: it adds at most 0.2 seconds. A `context.pack`
makes one for its memory search or its listing and one for its stack section, and a
code answer one for each read of a file's lessons. Each comparison carries at most
twenty bodies, so an answer made of several carries as many for each. A file's lessons
read, and the `memory_stack` section and the no-query listing of a `context.pack` with
`deadline_ms`, give their comparison at most half of the time they have left, which
leaves the rest of the read the other half: a comparison that ends later reads
`unknown`. The rows a code answer lists
as the decisions about its paths (`code.why`, `code.catch_up`, `code.review_brief`)
carry no guidance and are not compared. With `code_result_lessons_tokens` set, a
lesson's tokens count its `use_guidance`: the lesson of a disputed definition costs up
to about 850 tokens more, with three other definitions of 600 characters each, and the
cap can leave it out.

Under the Postgres authority the comparison locates the definitions in ClickHouse and
waits for no publication, on every read alike: a definition committed and not yet
published is not compared until it is, and a located definition is compared at the
text its Postgres head holds.

Hosts can validate leads against other sources and follow applicable instructions
under their own policy. They choose the answer's audience before retrieval and enforce
the permitted actions. Guidance adds no model call and changes neither publication nor
procedure matching. Older servers and results without a maintained revision may omit
the field.

| Operation               | Role   | Answers                                                                                                                                                                 |
| ----------------------- | ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.history`        | viewer | Every version of a key, newest first, including tombstoned and redacted versions.                                                                                       |
| `memory.changes`        | viewer | The keys that changed between two record times, with the kind of each change and no memory text.                                                                        |
| `memory.provenance`     | viewer | Where the live row came from: source trace, writer, source class, the conversation it was extracted from.                                                               |
| `memory.evidence`       | viewer | The source turns a fact was extracted from, with the supporting span and how each link was made.                                                                        |
| `memory.backlinks`      | viewer | What points at a row: versions, digests, typed links in and out, evidence count, entity neighbours.                                                                     |
| `memory.lineage`        | viewer | The promotion trail of a shared memory: who promoted it, from which rows, through which review.                                                                         |
| `memory.verify`         | writer | Attest that a row is true as the signed-in person or service account, or revoke the attestation.                                                                        |
| `decision.review`       | viewer | Confirm, correct or mark wrong a decision, withdraw your own confirmation or mark, or accept or decline its proposed revision; who may do each is decided per decision. |
| `decision.review_queue` | viewer | The decisions that wait for a reviewer, by what each waits for, or the decisions marked wrong, a page at a time.                                                        |
| `memory.redact`         | admin  | Scrub the value of one historical version, keeping the row and its audit entry.                                                                                         |
| `namespace.rollback`    | admin  | Return every memory head in a namespace to its version at a point in time.                                                                                              |
| `namespace.snapshot`    | admin  | Export a namespace's curated state as a JSON payload.                                                                                                                   |
| `namespace.restore`     | viewer | Import a snapshot into a fresh namespace, or an existing one the caller administers; never a collection.                                                                |

`namespace.snapshot` and `namespace.restore` are not MCP tools. Field lists are in the
operations reference under [memory](../../reference/operations.md#memory) and
[namespace](../../reference/operations.md#namespace).

## Versions: `memory.history`

`loom.memory` holds current state and is read with `FINAL`, so a merge keeps only the
newest version of each row. `loom.memory_versions` is an append-only mirror filled by a
materialized view on every insert; it is the history that `memory.history`,
`memory.redact` and `namespace.rollback` read.

A history row carries `version` (the write's nanosecond epoch), `written_at`, `value`,
`confidence`, `pinned`, `expires_at`, `tombstoned_at`, `redacted_at`,
`redaction_reason`, `content_sha256`, `agent`, `actor` and `source_class`. It also
carries the version's `tags`, its attestation (`verified_by`, `verified_at`,
`verified_sha256`) and its lock (`lock_mode`, `lock_reason`, `lock_until`). `created_at`
is the row's first write and repeats on every version. `actor` is who wrote the value
the version holds, which for a version that changes only the row's state is the writer
of the version before it ([who wrote it](#who-wrote-it-actor-and-source-class)).
`agent="*"` spans every writer of the key. `content_sha256` is the hash of the value the
version serves: the hash `memory.get` answers for it as the head, which
`if_match_sha256` and a required suite's results take. Under the ClickHouse authority an
object's stored text can hold a null member, an empty object, a whole float or a dotted
key that the served value drops or renders otherwise, so the hash of that text can
differ. Under the Postgres authority a head serves its stored text. A history row's
`value` is the stored text, so for such an object under ClickHouse `content_sha256` is
not the hash of `value`.

A version whose `status` is `rejected` carries `rejection_reason`: the reason
`memory.reject` was called with (at most 512 characters), or the one stored for a
rejected proposal, which is the reason `memory.proposal_decide` was given,
`proposal rejected` when it was given none, or `owner policy:` and the policy for a
proposal the namespace's `proposal_policy` rejected. Whoever can read the key's history
can read it. It is null on a version that is not rejected, on one `memory.reject` rejected
with no reason, on one `memory.update_by_id` wrote with a `value`, changed or not, and on
one `loom import-clickgap` wrote with other text over a rejected lesson. A caller's reason
can quote the value it rejected, so [`memory.redact`](#scrubbing-history-memoryredact)
clears the stored reason of each version it scrubs, and the history returns a reason only
where it returns the version's text: a redacted or anonymized version and one with
`withheld: "refused"` carry null.

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="auditor") as agent:
    for v in await agent.memory.history("customer/4812/plan", agent_id="*"):
        print(v["written_at"], v["actor"], v["source_class"], v["value"])
```

Each row also says what the revision meant in time. `valid_from` is when its content
starts to hold, and `valid_basis` says where that time came from: the stated start, the
time the text anchors to, or the key's first write. A revision with no stated start
whose anchor and first write fall on or after its end held from an unknown time:
`valid_from` is null, and `valid_basis` says where it would have come from. `valid_to`
is the stated end.
`retired_at` is when the retirement a revision records took effect, null on a delete
and on a later write of a retired key, and `amend` marks a correction bounded to its own span. `held_for` is the record-time period the revision stood for:
`start` is when it was recorded and `end` is when the next listed revision was, null
for the newest.

`since` and `until` keep the revisions recorded after `since` and at or before `until`.
`next_cursor` is present while older revisions remain: send it back as `cursor` with the
same identity, key, `since` and `until`. A page may hold fewer rows than `limit`. A
server that does not read these three fields names them in `ignored_args` and answers
the newest revisions; the Python client raises on that answer.

```python
    page = await agent.memory.history("customer/4812/plan", agent_id="*", since=last_week)
    while page.next_cursor:
        page = await agent.memory.history(
            "customer/4812/plan", agent_id="*", since=last_week, cursor=page.next_cursor
        )
```

`loom history versions <key> --namespace <ns>` prints one line a revision with the
writer it stores after `written by`, the period it stood for and, for a rejected
revision, `rejection reason:` and the reason on the same line; `--json` prints the
answer with `rejection_reason`. `--diff A B` reads the two versions and prints when
each was recorded, the writer it stores after `written by` and a unified diff of their
texts, or says which side is redacted or withheld. In the dashboard, a memory's
**History** shows the reason under a rejected version. Tick **Compare** on two versions
there: each is read by its version, and the drawer shows the writer it stores, when it
was recorded, its source and the period it stood for, then the difference of the two
texts, or why a side has none. A delete's side names no writer.

A tombstone is a version too, so a delete shows in history. Its `actor` is the writer of
the version it removed: [the audit log names who removed it](#who-removed-a-memory).
`memory.restore` can
reverse an automatic tombstone, or the tombstone of a version withdrawn by
`memory.delete_version` with `withdraw_version`, within 14 days when no permanent refusal
exists. The row
comes back with the status it had before the delete, read from the version below a
tombstone that recorded `tombstoned` (`memory.dedup_resolve`, a blacklist sweep, a
`conflicts.resolve` `contract`). A duplicate whose canonical is no longer served, and a
`conflicted` row that no peer still in conflict lists back, come back `active`. A live row
whose status is still `tombstoned` has no delete time, so a `memory.restore` call brings
it back at any age, at its status before the delete. If it was a duplicate whose
`duplicate_of` is now empty, it comes back `active`. The dashboard lists such a row as
live and offers no Restore for it.

`memory.history` lists a revision, a delete aside, only where a read of that version
would serve it or answer with its marker, and returns its text only where that read
would. A key with no row today, a key an unfinished erasure may reach, a key past the
namespace's retention window and a key labelled `high` in any version whose row is past
its expiry list no revisions. Neither does a key whose newest write has not reached the
version history yet: a read of one of its versions answers `pending` until it has. A key
deleted and written again lists no revision of the earlier life once the retention
window has removed that life. Every revision of a key at or below the newest revision an
expiry anonymized is listed as its redaction marker, with no text or hash, and a revision
written after it is listed as any other. The anonymized revision's `redaction_reason`
is `expired:anonymize`, followed by `|<expire_reason>` when its write gave one; an
earlier revision it redacts names `expired:anonymize` alone: the expiry reason may be
text copied from outside Loom, and only the anonymized revision names the class it was
written under. A `memory.redact` of the anonymized revision leaves that reason as stored
([scrubbing history](#scrubbing-history-memoryredact)). A revision whose text matches a
deletion is listed with `withheld: "refused"` and no text. A revision listed without its
text, a redacted one too, carries no `verified_sha256`, no `lock_reason` and no tag that
holds `set-aside-note:`, `sensitivity:` or `attribute:` in any case, each taken from that
text or written about it; it keeps `verified_by`, `verified_at`, `lock_mode` and
`lock_until`.

The first page of a decision key's whole history (no `cursor`, `since` or `until`) also
lists the decision's versions by said time, each with its sources, in `decision_versions`,
under the same checks
([a decision's history](../tasks-and-decisions.md#a-decisions-history)). The Python
client returns them as `rows.decision_versions`.

To read one key as it was at an earlier time, send `known_as_of` or `as_of` on
`memory.get`, `memory.get_by_id` or `memory.bulk_get` ([past-time reads](./past-time-reads.md)).
To search what was recorded at another time, send the same fields on `memory.search`,
`search.query` or `memory.ask` ([search and ask](./past-time-reads.md#search-and-ask)).

### Bringing an earlier version back

An earlier version comes back as a new version on top of the current one. No version is
removed or rewritten: the history then holds the text that was wrong, the versions
around it and the restore. It takes two calls: read the versions, then revise the row by
its id with the chosen `value` and the newest version's `content_sha256` as
`if_match_sha256`. A row written with a `char_limit` takes a third: a version does not
carry the cap, so `memory.get` reads it and the revision passes it back.

From a terminal, `loom history restore <key> --namespace <ns> --version <stamp>` prints
the two texts and the hash of the current one, and writes with
`--apply --if-match-sha256 <hash>`; `loom history versions <key> --namespace <ns>` prints
the stamps.

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="auditor") as agent:
    versions = await agent.memory.history("customer/4812/plan", agent_id="*")
    head, earlier = versions[0], versions[2]
    # Needed only for a row written with a char_limit.
    row = await agent.memory.get("customer/4812/plan", agent_id=head["agent"])
    await agent.memory.update_by_id(
        head["memory_id"],
        earlier["value"],
        if_match_sha256=head["content_sha256"],
        char_limit=row.get("char_limit"),
    )
```

`memory.update_by_id` changes the value alone: the row keeps its tags, pin, files and
expiry. It writes `char_limit` as the call gives it, so a revision that leaves it out
removes the row's cap. The write is refused where any revision is:

- a row that changed since the read answers 409 `PRECONDITION_FAILED` and writes nothing;
- a `read_only` lock answers 423 `LOCKED`, and an expired row 409 `EXPIRED`;
- a row deleted since the read answers `updated: false`, and so does an id that two
  namespaces the caller can write both hold (a namespace restored from a snapshot keeps
  the memory ids): `memory.update` revises that row by its key.

A redacted version holds no value to bring back. A namespace's guide is restored the same
way: read the earlier revision with `namespace.guide_get` and its `revision`, then save
its `content` with `namespace.guide_set` and the current revision as `expected_revision`
([a namespace's guide](../namespaces-and-sharing.md#a-namespaces-guide)). The dashboard
makes both pairs of calls from a memory's and a guide's **History**
([the pages](../dashboard.md#the-pages)).

Typed records keep a version history too. `memory.record.query` with `known_as_of` returns
the records a schema held at a record time, and with `as_of` the record that applied at a
world time ([typed records and definitions](past-time-reads.md#typed-records-and-definitions)).

## What changed between two times: `memory.changes`

`memory.changes` lists the keys of a namespace whose newest version at `until` differs
from the one at `since`. Both are record times: `since` is exclusive, `until` is
inclusive and is the time of the read when it is not sent. `agent`, `user_id` and
`session_id` keep the list to one agent, user or session; without them, or with `*`,
it holds every key the token may read. A generated client sends its own agent unless
the call names one, so it passes `agent: "*"` for the whole namespace. A key whose only event in the window is its expiry has no
version there and is not listed.

Each entry names the key and its identity, the `kind` of the change, the versions
before and after with the time each was recorded, `changed_at`, the `actor`,
`source_class` and `source_trace` of the after version, `text_changed` and
`versions_in_window`. The `actor` is who wrote the value the after version holds: for a
`deleted` change it is the writer of the version that was removed, and
[the audit log names who removed it](#who-removed-a-memory). The `source_trace` is free
text its writer sent, so the op is a content read: it takes `audience` and answers only
what the caller and the audience both read, like `memory.history`. No entry carries the
memory's text: read the two versions with `memory.get` and `version`, which applies that
read's guards.
The kind is the first of these that
holds, where in force means the status is `active` or `conflicted`:

| Kind       | When                                                                           |
| ---------- | ------------------------------------------------------------------------------ |
| `deleted`  | The newest version at `until` is a delete.                                     |
| `added`    | The key had no version at `since`.                                             |
| `restored` | In force at `until`, and deleted at `since` or at some time inside the window. |
| `added`    | In force at `until` and not at `since`.                                        |
| `retired`  | In force at `since` and not at `until`.                                        |
| `revised`  | Any other change.                                                              |

A key stored again with the text and status it had has a newer version, so it is listed
as `revised` with `text_changed: false`. `memory.touch`, `memory.lock`, `memory.unlock`,
`memory.unpin`, an attestation (`memory.verify`) and the `entity_extractor` worker tagging
the row each write such a version.

A key a read by key would not serve has no entry and is not counted, as in
`memory.history`: its head is gone or one you may not read, an erasure stamped it
deleted, the retention window passed it, it is `high` and past its own expiry, or the
history has not reached its current version yet. A count then never says that a key you
cannot read changed. A head that changes while the read runs is one exception: such a
key can be counted with no entry, and a page can then hold fewer entries than `limit`.
A `high` key whose own expiry passes between two pages, with no retention window in
force, is the other: the later page keeps the first page's counts, so the key stays
counted and in `cut`, and no later page lists it.

`counts` holds the number of changed keys of each of the five kinds over the whole
window. It is the same on every page, and neither `kinds` nor `limit` narrows it.
Under a retention window each page counts again, without the keys that have passed
their deadline since the page before: no later page lists them.
`kinds` keeps the entries to those kinds. Entries are in key order, 500 a page by
default and at most 5,000. While `truncated` is true, send `next_cursor` back as
`cursor` with the same `since`, `until`, identity fields, `kinds` and audience; a read
that sent no `until` keeps the first page's time on every page.

`coverage` is on every answer and names each reason the list may be incomplete: `since`
is before the history the namespace keeps, keys past the retention window may have
left, writes near `until` may not have settled, and `cut` with the number of keys left
when more pages follow. Under a retention window or an erasure that number is a lower
bound, at least one: a later page's counts leave out a key that has left since an
earlier page listed it. A key an unfinished erasure may reach is in no page and no
count, and a namespace under erasure answers as an empty one.

```python
    page = await agent.memory.changes(last_week, kinds=["deleted", "retired"])
    print(page["counts"], page["coverage"]["summary"])
    for change in page["changes"]:
        print(change["kind"], change["memory_key"], change["changed_at"], change["actor"])
```

`loom history changes --namespace <ns> --since <time>` prints the counts, one line a
change and the coverage sentence; `--all` follows the cursor, and `--fail-incomplete`
exits 3 when the last page is not complete or a page names a gap other than `cut`. On
the Memories page, **Changed since** under a record time lists the same changes, and
the address keeps the time as `?changed_since=`. The counts are chips: pressing one
keeps the rows to that kind and leaves the counts as they are. A row opens its memory
with the change's two versions ticked for a comparison. A line and a row both show the
entry's `actor` after `written by`, and both mark a `revised` entry whose `text_changed`
is false with `text unchanged`.

For one instant, `memory.changes` with that `since` and a `namespace.rollback` dry run
to it name the same keys, with two differences: a judged retirement that took effect
after the instant is listed here as `retired`, and the dry run, which compares each live
row with its version then, does not name it; and a key whose live row holds what its
version then held, changed back since or returned by a rollback, is listed here and not
by the dry run. `memory.changes` also reads any closed window, writes nothing
and adds the kind, the two versions and the writer each after version stores.

The op is experimental and is not in an MCP tool listing; an agent calls it through
`loom_op`. It adds no work to a write or to another read. A page reads the versions of
the keys up to the one that ends it, so its time follows the page size and not the keys
that come after. It reads further where the window changed few keys of a large scope,
or where few changes are of the `kinds` asked. The first page of a read also counts
the whole window, so its time grows with the keys the window changed; under a
retention window every page does.

Measured on one ClickHouse node, on 250,000 keys with ten versions each, of which
100,000 changed, in pages of 500: a page answers in 0.57 s at the median and 0.91 s at
the 95th percentile, inside the op's 1.5 s budget, and the first page in 1.9 s, past
it. For a window that changed about that many keys or more, narrow the read to an
agent, a user, a session or a shorter window.

```bash
LOOM_PAST_TIME_KEYS=100000 pytest tests/integration/test_memory_changes.py -k many_keys -s
```

## Who wrote it: actor and source class

The server sets `actor` (`human:<subject>`, `process:<subject>`, or `worker:<name>` on a
row a worker wrote under its own name) and `source_class` on every row from the token
and the operation. The `source_class` values are in [memory
concepts](../../concepts/memory.md). A request may only downgrade its class to
`external`, `imported` or `derived`. `memory.history` and `memory.changes` name
`imported` for a version that stores no class, written before rows stored one, or a
class Loom does not know, so over MCP such a version is fenced as copied text
([provenance](../provenance.md)): its `source_trace` on both, and on `memory.history`
its `value` (the keys of an object too), `tags`, `redaction_reason`, `rejection_reason`
and `lock_reason` as well. The dashboard's comparison of two versions names the source
of such a version `imported`.

A `memory.pin` that restates the live value keeps each of the row's `source_trace`,
`source_class` and `source_resource_id` its request does not change: a pin of the same
text says nothing about where the text came from. A trace a request may carry, or a
resource id, sent back as the row holds it is kept, not named, so a caller that reads a
row and pins it with both keeps what one that sends neither keeps. The trace kept may be
one only the server writes, and the class kept is the stored one, so a row that stores
none keeps none and reads `imported`. A class sent back as a read names it is kept, not
named, too: `imported` for a row that stores none, and for a decision's row the class a
read names with the people of its record, which can be another than the one it stores
([provenance](../provenance.md#copied-text-reaching-a-model)). A pin that names
`imported` for a decision's row that stores `external` keeps `external`, with no read of
the record: a read names `imported` there when the record stores it, and stored it would
return an unattested `external` row to `memory.ask` answers. A caller that means
`imported` says so with a `memory.set`, or with a pin that names another trace. A pin
that cannot read the record stores any other class it sends. Another trace, another
resource id and another class the request names are the caller's, decided as on any
write. A request that names another trace and no class stores the class that trace gives
any write, not the stored one, so no version holds a trace beside the class of another
version. The pin keeps the row's grade and evidence, such as a `cited` row's references,
when it names no other trace and no other resource id; a pin that names one sets them as
any write does. The pin restates the live value when it sends the value as it was
written or as a read serves it: a read can serve an object without its null members and
empty objects, and a whole float as an integer. For the rest of the write a value sent
as a read serves it is a changed value: a `read_only` lock refuses it, the reinforcement
count restarts, and the tags and `evidence_class` are the request's. A pin of another
value and a `memory.set` store what their request says.

`actor` names who wrote the value a version holds. A write of a value stores its caller:
`memory.set`, `memory.pin`, `memory.bulk_set`, `memory.amend`, and a caller's
`memory.update` or `memory.update_by_id`, whether or not the text changes. A fact that
extraction writes under a key that holds a row is such a write: it stores the caller of
the window, or for a queued window the writer it was queued under. An extraction that
adopts an undecided memory a user decided revises that row and keeps the row's writer. A
version that changes only the row's state stores the `actor` of the version it was
written over: a lock or an unlock, an unpin, an attestation, a restore and a delete. A
version that `namespace.rollback` reinstates stores the `actor` of the version it
reinstates, and the tombstone of a key the rollback removes stores that of the version
it was written over. `locked_by` and `verified_by` name who locked and who attested. A
row therefore stays its writer's through a delete and a restore, and a delete's `actor`
is the writer of the version it removed, not who removed it.

`memory.provenance` returns both, plus:

- `source_trace` and a `source_kind` derived from it, with a `source_label` in words;
- the `source_resource_id` the writer cited;
- the conversation `thread_id` and `thread_exists` (false when the namespace does not
  record transcripts, when the transcript is gone, when the caller's read scope does not
  read it (a token narrowed to one user or one session reads none), when none of its
  turns is in the caller's [session reach](../../architecture/security.md#session-reach),
  and when the namespace directory or the thread could not be read, which `degraded` names
  as `thread_unread`);
- the newest 50 authored links (`memory.link`) touching the key, both ways, leaving out a
  link whose other end is a key the caller is not served, as `memory.backlinks` does. A
  token narrowed to one user or one session is listed only the links whose other end holds
  a live row of its own that it may read, whatever the row's status, or is a session digest
  it is served. When the links cannot all be judged, none are listed and `degraded` names
  `links_unread`;
- for a key a copy wrote (`memory.copy_to`, `memory.cross_promote`, a copy rule's run),
  `copied_from_namespace` and `copied_from_memory_id`, the lineage the copy stores, and
  `copied_from_key`, the source's key while it is live there. Later writes to the key keep
  the lineage, so the three describe the key's history, and the label describes the live
  version's own trace. All three are "" for a caller who does not read the source
  namespace, and when the read of the source fails, which `degraded` names as
  `copied_unread`. A `memory:<namespace>/<key>` trace is labelled from its text, as an
  `app` trace is: "From `<namespace>` · `<key>`".

The first rule that matches the trace names the kind. The `source` of a listed
[proposal](writing.md#proposals) names its `kind` by the same rules.

| `source_trace`                                            | `source_kind`  |
| --------------------------------------------------------- | -------------- |
| empty                                                     | `manual`       |
| `conversation:<thread>`                                   | `conversation` |
| `learning:<candidate>`                                    | `learning`     |
| `run:<run>`                                               | `run`          |
| `contrast:<session><<session>`                            | `contrast`     |
| `curated_doc://<address>#<heading>`                       | `document`     |
| `memory:<namespace>/<key>` (not `memory://`)              | `memory`       |
| `extract:...`, `pipeline:set_from_messages`               | `extracted`    |
| `observe...`                                              | `observed`     |
| `consolidate...`, `memory.consolidate`, `profile.fold...` | `consolidated` |
| any other `<scheme>://...`                                | `app`          |
| anything else                                             | `other`        |

In the dashboard, the memory drawer's **Provenance** section shows **Written by** with
the writer and the source class, such as "Reporter bot · observed". It names a person by
their subject, a service account by its bot name, any other `process:` writer by the
name its `actor` holds, such as "consolidation", and a worker that writes under its own
name (`worker:<name>`) as "Loom (code-pr-decisions)", and reads **Someone** for a writer
a user erasure removed. A `manual` row shows no **Source**: the kind says only that the
write carried no trace, whoever made it. A row records no writer when a call that
carried no token wrote it directly on a server that runs without sign-in. Such a row
shows no **Written by**, whatever its class, and with nothing else to show the section
reads "Nothing recorded about where this memory came from."

Search hits carry `source_class` and `verified`, which the optional trust term
(`LOOM_MEMORY_SEARCH_TRUST_WEIGHT`) reads.

A row that an accepted [correction plan](../../architecture/corrections.md#the-published-row)
published carries the trace `correction:<correction_id>:<item>`, the reviewer as
`actor`, the class `derived`, the first cited document as `source_resource_id`, and the
grade `cited` with the references to the cited revisions. A `memory.update` that keeps
the text and a `memory.pin` that restates it and names no trace and no other class keep
the trace and the class. Such a pin keeps the document, the grade and the references too,
unless it names another document; an update that sends the text drops those three. A
`memory.set` of the row, a pin that names a trace, a revision that holds another text, a
copy of the row and a restored row drop the trace. The server alone writes a
`source_trace` that starts with `memory.delete_version:`, `memory.withdraw_version:`,
`copy_rule:`, `correction:`, `amend:`, `decision_cascade:`, `memory.set_aside:` or
`live.proven:` (a [proven query](../live-queries.md#proven-queries)'s): a caller's write
that carries one is refused with 422.

The [knowledge factory walkthrough](../../use-cases/knowledge-factory.md#revise-the-lesson-and-verify-its-history)
shows how to revise a saved lesson after its source changes and check the new
citation alongside the old wording.

### Who removed a memory

No memory row stores who removed it. The audit log does: the call that removed a memory
leaves a row whose `actor` is the caller, the token's subject. Read it with
[`audit.list`](../observability/audit.md#reading-the-trail), filtered on the event type
and, to find one caller's removals, on `actor`.

| Removal                                                                              | `event_type`            | The row names                                                                                        |
| ------------------------------------------------------------------------------------ | ----------------------- | ---------------------------------------------------------------------------------------------------- |
| `memory.delete`                                                                      | `memory.delete`         | the key and the identity it was deleted under                                                        |
| A request to forget in `memory.set_from_messages`                                    | `memory.delete`         | the same for each key, with `via: memory.set_from_messages` and the marks described below            |
| `memory.delete_version`                                                              | `memory.delete_version` | the key and the version                                                                              |
| `memory.apply` with `action: delete`                                                 | `memory.apply`          | each key of `target.keys`, or each key and version of `target.rows`; no key for a filter or a search |
| `memory.clear`                                                                       | `memory.clear`          | the agent and the user it cleared, and no key                                                        |
| `namespace.rollback`                                                                 | `namespace.rollback`    | `as_of`, counts of the keys the caller sees reinstated and removed, `memory_keys` if named           |
| `blacklist.sweep`                                                                    | `blacklist.sweep`       | the pattern's id, and no key                                                                         |
| `blacklist.add` with `sweep`                                                         | `blacklist.add`         | the pattern's length, and no key                                                                     |
| Another op that deletes (`memory.move`, `memory.dedup_resolve`, `conflicts.resolve`) | the op name             | the naming fields of its input                                                                       |

A `namespace.rollback` that writes or leaves keys whose live row its caller does not read
leaves a second row for them once it has answered, with `apart: true`, which only a reader
of every row it wrote or left and every row under them is served
([rolling a namespace back](#rolling-a-namespace-back-namespacerollback)).

A request to forget writes one row for each key it removed. `memory.set_from_messages`
has no audit row of its own and the row of its bulk write names the keys it wrote, so
only these rows say who removed a key. The row's `actor` is the subject that the row of
a `memory.delete` call names for the same principal, so one `actor` filter finds a
principal's `memory.delete` calls and the requests to forget in the windows they sent,
queued ones included. A queued window is extracted later, with no token: its row names
the principal the window was queued under, has the time of the extraction and no request
id, and says so with `queued: true`. A window with no principal behind it that is
extracted inside its request names the one user of a single-user server that only its
own machine reaches, and `anonymous` anywhere else. Extracted from the queue it names
`process:extraction-worker` on every server. A session that one of Loom's workers
replays on its own names `process:loom` on every server: no request stands behind it.

In two cases the `actor` is not the one a `memory.delete` call of the same caller
names:

- On a single-user server the row of a queued window names `process:extraction-worker`,
  where the user's own `memory.delete` call names the server's one user: the queue
  keeps no principal for a window sent without a token, and the address its request
  arrived on is not known when it is extracted.
- A service account whose subject is the name of one of Loom's own pipeline actors
  (subject `consolidation`, which reads as `process:consolidation`) is named on a
  queued window's row as that process, `process:<name>`, so an exact `actor` filter on
  its subject misses those rows.

A delete that Loom refuses leaves no row: a locked memory, a memory only a person may
delete and, in a window that declares a `source_class`, a row revised since the window
read it are refused before a tombstone is written, so the key was not removed. A row
with `outcome: unconfirmed` is a delete that failed or was cancelled. Its tombstone may
have landed, and the next attempt of the window then finds no row to remove and writes
no audit row: `memory.history` of the key shows whether it was removed. A queued window
that fails is retried, and a delete that fails again leaves another such row, so a key
can have one row with `outcome: unconfirmed` for each attempt.

A row that names no key is matched to its deletes by time: `memory.changes` with
`kinds: ["deleted"]` over a window that ends at the row's time lists them. Under the
Postgres memory authority every committed revision also leaves a `memory.revision` row:
a delete's holds the key, the version and `tombstoned: true`, and its `actor` is the
caller as `human:<subject>` or `process:<subject>`.

An audit row is written after the call succeeds, and its insert can fail without failing
the call ([limits](../observability/audit.md#limits-and-failure-modes)), so a removal can
lack its row. The rows of a window's requests to forget go in one insert after the
window's deletes: a process that stops after a delete and before that insert loses the
row, as it loses the row of a `memory.delete` call that finished and is not yet audited.
A delete that one of Loom's own workers writes has no caller to name.

## Evidence: which turns a fact came from

Extraction links each fact to its turns in `loom.memory_belief_sources`.
`memory.evidence(memory_key)` returns those links with the turn's text (up to 600
characters), role, time, the supporting `span`, and how the link was made:

| `scope`   | `support_type`    | Meaning                                                      |
| --------- | ----------------- | ------------------------------------------------------------ |
| `cited`   | `extracted_from`  | The extractor named the supporting turn.                     |
| `lexical` | `lexical_support` | The server matched the fact to its best turn.                |
| `window`  | `window`          | Nothing matched; the whole extraction window is linked.      |
| `derived` | `derived_from`    | Consolidation lineage: the item is the source memory's text. |

The response counts links by scope, so a check can tell a cited fact from a loosely tied
one. For a conversation's exact wording, `memory.recall` searches the stored turns
([extraction](./extraction.md)).

`loom.memory_belief_sources` keeps one row per namespace, key and turn, with no memory id
in its key: another user's row can share the key, so a later link of another memory with
the same key replaces a memory's link to a turn, and a later live link ends a tombstone.
`memory.evidence` reads each link by its latest row, the one a merge keeps, and lists the
links whose latest row names the memory and is live, oldest first by that row. Where the
rows carry different seconds of `created_at`, the answer is the same before a merge as
after it: a turn two memories link in different seconds is listed for the memory of the
later link alone, and a link written again in a later second than its tombstone is listed. `created_at` is whole
seconds. A tombstone wins a tie, so a link written again in its tombstone's second is left
out until a merge keeps the row written last, and of two live links of one second the read
takes the first it meets until a merge keeps the one written last. A turn linked under both
the namespace and its derived shadow is listed once, with the span of its latest link. The
evidence count of `memory.backlinks` judges each link of the key's live memories the caller
reads by its latest row the same way.

An item also names the recorded turn it came from. A capture may send each message's
`msg_id`, its id in the conversation recorded under the request's `session_id`; the Claude
Code and Codex plugins send the transcript row's id, or the turn journal's, which their
conversation capture records the turn under. The evidence row keeps it in its metadata.
`thread_id` is the row's `session_id` when that conversation holds a live turn in the
caller's session reach, as `conversation.get` opens one
([session reach](../../architecture/security.md#session-reach)), `msg_id` is the turn while
it is live and in reach, and `recorded` says whether there is a conversation to open; it is
null when the capture named no session (`session_id` `-`), for a `derived` item, and when
the item's evidence row is not readable: deleted, or outside the user or session a token is
bounded to. A token bounded below the namespace gets no link. When the namespace directory
or the turns cannot be read, no item gets a link, the excerpts are still served, and
`degraded` names `turn_links_unread` ([conversations](../conversations-and-sessions.md)).
In the memory drawer's Evidence section, **Open turn** opens the replay at the turn,
reading up to five pages of turns to reach it, and **Open session** opens the conversation
when the turn is gone or the capture named no turn. Otherwise an item whose capture named a
session says it is not in Conversations for the reader, in one text whether it was not
recorded, was deleted or is out of reach.

## Lineage

- `memory.consolidate` and period digests write one `derived_from` link per source into
  `loom.memory_belief_sources`; `memory.evidence` returns them as `derived` items. An item
  carries its source memory's text while that memory is live, readable to the caller and
  not `high`, read under the Postgres authority from the authority's heads; any other
  source leaves the item's text empty, as for a source that no longer exists.
- A session digest lists the keys it compressed, a current-state observation the key of the
  memory row it repeats and a derived aggregate the keys of the memories whose derived
  facts it lists or reads a sum's unit from (`derived_from` on a `summary`, an
  `observation` and a `derived` hit).
- `memory.lineage` (`scope="shared"`) walks a shared memory's promotion: the event, who
  promoted it, the supporting rows, the learnings candidate it came from when one matches
  (`match_confidence` `exact` or `inferred`), and the audit events. `mechanism` is
  `review`, `import`, `auto` or `unknown`.
- `memory.backlinks` is the inverse: what points at a row. Its `evidence_count` counts
  the turns linked by the live source links of the key's live memories that the caller
  reads. It counts each turn once, however many memories link it, under the namespace or
  its derived shadow; `memory.evidence` lists a memory's turn once across the two. It
  counts none of a deleted memory or of another row of the key the caller does not read.
  With `dependents_only` it reads `dependents_total` alone, how many memories rest on the
  key, and leaves every list empty. A key held only by rows the caller does not read
  answers, in either form, as a key nothing names: `found` false, nothing listed or
  counted, and, besides the key check, the statements such a key sends.

`memory.delete` retires a consolidated summary whose sources are all gone and downgrades
one with surviving sources to `conflicted`.

## Attestation: `memory.verify`

`pinned` and `confidence` do not say who checked a fact. `memory.verify` records that: the
actor from the caller's token and the content hash they attested. Address the row by
`memory_id`, or by `namespace` and `memory_key` with the writer identity. It needs writer
on the row's namespace.

Send `if_match_sha256`, the `content_sha256` that `memory.get` or `memory.get_by_id`
returned for the content being attested, and the call attests only that content. A row
that holds other content answers 409 `PRECONDITION_FAILED` with `current_sha256` and
writes nothing: read the row again and attest what it says, never the returned hash
unread. The 409 of a `high` row carries no hash. `revoke=true` takes the same
precondition. Without the field the call attests the row as the server reads it, so an
edit that lands after the caller's read is attested unseen.

```bash
loom call memory.verify memory_id=<memory_id> if_match_sha256=<content_sha256>
```

`memory.get` and `memory.get_by_id` return `verification`, derived from the stored hash
and the row's current one:

| `verification` | Meaning                                                           |
| -------------- | ----------------------------------------------------------------- |
| `human`        | A person attested and the content has not changed since.          |
| `process`      | A service account attested and the content has not changed since. |
| `stale`        | Someone attested, and the content has changed since.              |
| `none`         | Never attested, or revoked.                                       |

A JSON memory restored under the Postgres authority can read `stale` with its content
unchanged: its hash is taken of the text it serves
([snapshots](#snapshots-namespacesnapshot-and-namespacerestore)).

`namespace.worklist` lists the active and conflicted rows of a namespace whose
verification went stale, under its `stale_verification` kind, the most read key first,
with who verified each and when
([the worklist](../namespaces-and-sharing.md#the-worklist)).

- An edit makes an attestation `stale` until someone re-verifies, except that a person's
  own edit of a text a person verified verifies the new text under the editor's name.
  `memory.history` serves `verified_sha256` on a version whose served text it names: a
  version that carries the attestation of an earlier text lists who attested and when,
  and no hash ([versions](#versions-memoryhistory)).
- `revoke=true` clears it; revoking a row with no attestation writes nothing
  (`changed=false`). Every attestation writes a version dated now, a repeat by the same
  actor on an unchanged row too.
- A row whose `expires_at` has passed answers `found=false`, as `memory.get` reads its
  key: it takes no attestation and no revoke.
- Without sign-in, a call with no `actor` attests as `human:you` only when it is the
  single user's own HTTP call from this machine; otherwise (over MCP, or on a server with
  no single user) it is refused with 422, and an agent passes `actor: "process:you"`.
- The `human:` prefix comes from the token, so an agent cannot mark its own write human.
  The body's `actor` is read only in dev mode without auth. On a single-user server only
  this machine reaches, the one `human:` actor is `human:you`, named or by default, and
  it is accepted only from the HTTP op transport on this machine, never over MCP
  ([the one user](../../architecture/security.md#the-one-user)).
- Snapshots and restores carry the attestation columns; a restore never strips
  `verified_by`.

### Still true

An attestation also says that the memory is still true, so it clears the marks that call
the memory out of date and were made up to that moment. No read shows them any more,
ranks the memory down or leaves it out for them:

- its [linked code](../../concepts/memory.md#memories-linked-to-code) changed, was not found
  again or is gone;
- code that its linked code calls or reads changed (`dependencies_changed`);
- [a PR or issue](../../concepts/memory.md#memories-a-pr-or-issue-made-out-of-date) it calls
  unfinished merged or closed;
- [a memory it rests on](../../concepts/memory.md#when-what-a-fact-rests-on-changes)
  changed;
- [a decision about something it names](#a-name-a-replaced-decision-was-about) was replaced
  or set aside.

A later change marks the memory again, and a code mark then names the later commit. A new
text ends the confirmation with the text it was of. A revoke brings back the marks that
still stand, and so does a review that leaves nobody standing behind a decision.
`marks_cleared` in the answer says whether the memory showed one of the two code marks before
the call.
`memory.get` keeps the state the last check left each link in under `code`, with
`confirmed: true` on a link whose mark is cleared; every other read counts that link as
`fresh`.

A person's attestation is renewed only by a person's own call: one with their own token
over HTTP, which the dashboard, the CLI and the SDKs make. When an agent or a service
account passes on that a memory is still true, and a person's attestation binds its text,
the call clears the marks, leaves `verified_by` and `verified_at` as they were, and answers
`attestation_kept: true`; the audit row carries the same field. Without sign-in every call
counts as the owner's own, but an agent's on a single-user server. A decision keeps a
person's own confirmation in the same way and also answers `attestation_kept`.

### A decision's review records

For a decision, the attestation is not the whole story. Every confirmation of a decision
is a review record in `loom.decision_reviews`, and the records are what is true:
`verified_by`, `verified_at` and `verified_sha256` are their projection. Every read of a
decision (`memory.get`, `memory.get_by_id`, search, recall, a list, `memory.chain`'s
`seed_decision`) serves `confirmation`, folded from its records:

| `confirmation` field | Meaning                                                                                                                                                           |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `state`              | `confirmed`: one or more people stand behind the current content; `corrected`: the current content is a reviewer's correction they confirmed; else `unconfirmed`. |
| `by`                 | The people who confirmed the current content and have not withdrawn, newest first, one entry each, with `actor`, `at` and `participant`.                          |
| `process_checked`    | A service account checked the current content. It is not a confirmation.                                                                                          |
| `stale_review`       | A person confirmed an earlier content: read it again and confirm.                                                                                                 |
| `needs_evidence`     | A steward asked for evidence after the newest confirmation.                                                                                                       |
| `marked_wrong`       | The standing mark that keeps the decision out, with who and when; `null` when none stands.                                                                        |

How the existing ops map onto records, for every decision:

| Call                                                            | Record                                                  | Repeated                                                                      |
| --------------------------------------------------------------- | ------------------------------------------------------- | ----------------------------------------------------------------------------- |
| `memory.verify` by a person                                     | `confirm`                                               | No record; `verified_at` moves to now                                         |
| `memory.verify` by an agent with a person's token               | `confirm`, kept as an agent's                           | No record; `verified_at` moves only while no person's own confirmation stands |
| `memory.verify` by a service account                            | `process_checked`                                       | No record                                                                     |
| `memory.verify revoke=true`                                     | `cleared`, when something stands at the current content | Nothing stands: no record, `changed=false`                                    |
| `stewardship.review result=confirmed`                           | `confirm`                                               | No record; `verified_at` moves                                                |
| `stewardship.review result=correction_requested`                | `cleared`                                               | Nothing stands: no record                                                     |
| `stewardship.review result=needs_evidence`                      | `cleared` and `needs_evidence`                          | One record per change of state                                                |
| `decision.review action=confirm` by a person                    | `confirm`                                               | No record, `changed=false`                                                    |
| `decision.review action=confirm` by a service account           | `process_checked`                                       | No record, `changed=false`                                                    |
| A person's own confirm after one an agent made with their token | `confirm`, `changed=true`                               | As the rows for a person                                                      |
| `decision.review action=correct`                                | `correct`, after the reviewer's version                 | 409: the content moved                                                        |
| `decision.review action=accept`                                 | `correct`, after the proposed revision's version        | 409: the content moved                                                        |
| `decision.review action=decline`                                | None: the proposal turns `declined`                     | 409 `no_pending_revision`                                                     |
| `decision.review action=reject`                                 | `reject`, then the status `rejected`                    | No record, `changed=false`                                                    |
| `decision.review action=withdraw`                               | `withdraw` of the caller's standing confirmation        | No record, `changed=false`                                                    |
| `decision.review action=withdraw` on a rejected row             | `withdraw` of the mark, then the status `active`        | No record, `changed=false`                                                    |

A person's withdraw undoes their own confirmation and the ones agents made for them of the
same content.

`verified_by` names the earliest person still standing behind the current content who is
not the decision's writer; else the writer, when they confirmed it; else the earliest
service account check. `verified_at` is the newest standing record of that kind.
Confirmations people made themselves come before those agents made for them, which decide
the two fields only while no person's own stands. A second person's confirmation leaves
`verified_by` on the first and moves `verified_at`; a withdraw moves `verified_by` to the
next person who stands. The writer comes last because every reader of `verified_by`
(`reviewed_only`, a copy rule's `verified` condition) asks whether another person stands
behind the row. A correction writes the reviewer's version under their name, so they are
its writer and its `verified_by` alike: `reviewed_only` serves such a decision, when the
extractor mined it from a document, while its `correct` record's result is the current
content. A decision a person recorded passes only once another person confirms it
([reviewed rows only](./search-and-ask.md#reviewed-rows-only)). Actors are compared and
stored case-folded.

An attestation made before review records were kept, by a server build that writes
none, or restored by `namespace.restore`, reads `confirmed` at once: a read folds it as
an `upgrade` record of the attestation's actor, and the `decision_cascade` worker stores
that record. A decision holds at most 500 records; past that, `memory.verify`,
`stewardship.review` and `decision.review` answer 422 `review_history_full` and the
decision reads `unconfirmed`. For a decision stored in its namespace's derived shadow,
the limit counts the records the caller reads: past 500 of every record of the decision
but not of those, a review is taken and folded from the records every reader of the
decision reads, except a withdraw that would reopen it, which answers 422
`review_history_full`; the decision's status there moves only towards `rejected`. Record
it again with `decision.record` to review it. A read that could not fold a decision's
records names `decision_trust: review_records_unread` (or `review_records_over_cap`,
past the limit) in `degraded` and serves it `unconfirmed`; the dashboard and
`loom review show` then say the decision's reviews could not be read instead of
labelling it.

A review writes its record, then what the records ask of the decision: its status, its
quote's edges and the attestation. When a later write fails, a retry finishes it (a
repeat writes no record), and so does the `decision_cascade` worker's next pass, which
reconciles every decision with a new record, and every six hours every decision with a
mark. Each write the worker makes leaves an audit row `decision.review.reconcile` by
`process:loom-review-reconcile`, naming the decision, its status, the deciding record and
the cause (`reject_unapplied`, `reopen_unapplied`, `edges_refused`, `edges_live` or
`projection`).

`memory.get` and `memory.get_by_id` take `include_reviews=true` to return `reviews`,
every record of the decision in order: `action`, `via` (`memory.verify`,
`stewardship.review`, `decision.review` or `upgrade`), `actor`, `at`, `participant`,
`fields` (the names a correction changed) and, for a correction, `before` and `after`,
the decision's text at those versions as `memory.history` serves them, `null` when that
version is gone or the decision reads `high`, and `source_class`, `imported` or
`external` when one of those versions was copied from outside Loom. A reject's `reason`
and a reviewer's `note` are served only to writers of the namespace. `loom review show
<memory_id> --history` prints the same list. The field is not listed on MCP tools.

### Reviewing a decision: `decision.review`

`decision.review` is a person's review of one decision, by its `memory_id`. `confirm`,
`correct`, `reject` and `accept` name the `content_sha256` the person read in
`if_match_sha256`; a review of other content than that hash answers 409 and writes
nothing. The hash covers the statement. An edit to the owner, due date or decision maker
can leave it unchanged. Read `memory.get_by_id` with `include_review_text` set to
`true`. Send both versions from the same answer when you preview or save a review.

- `if_version` takes `version_text` and checks the memory row.
- `if_record_version` takes `review_record_version` and checks the assignment record.
  Send the string unchanged. It identifies both the record and its version.
  A record write or restoring an earlier revision can change who owns the decision
  while the memory row stays the same. The value `absent` checks that the writer
  still has no active record.

A mismatch returns 409 without writing a review. Reload the decision and check the new
details before trying again.

- `action=confirm` says the decision is right as written. A confirm of a decision mined
  from a discussion (a meeting, a chat conversation, an email thread or an issue) says the
  discussion decided it, as written, not that the person agrees. It also confirms the
  owner and decision maker it names: one stored `field` or `asserted` is restamped
  `reviewed`, and the record's `fields` name them.
- `action=correct` with `fields` (`outcome`, `reasoning`, `alternatives`, `owner`, `due`,
  `decision_maker`) writes the decision's record and row again with those fields changed,
  under the same key and `memory_id`, by the reviewer, then records a `correct` that
  confirms the new content (`state: corrected`). The version is the reviewer's, which
  keeps the decision extractor from rewriting it. A people field sent is stored
  `reviewed`, and `""` clears it. `category` and `scenario` must stay as they are (422
  `key_change`: a new key is a new decision, recorded with `decision.record`); a
  correction that changes nothing answers 422 `no_change`; `fields` with another action
  answers 422 `fields`. With `dry_run: true` the correction is checked and not made: it
  takes no review lease, runs the review's checks, whether its text may be stored
  ([labels](../../architecture/labels.md#decisions-and-user-corrections)) and what it
  changes, and answers the decision as it stands with `dry_run: true`, storing and
  recording nothing. The blacklist and the new version's other checks run on the save
  alone. `dry_run` with another action answers 422 `dry_run`.
- `action=accept` with `proposed_revision_id` makes the decision's pending proposed
  revision its current version, said when its statement was, and records a `correct` that
  confirms it; `action=decline` with `proposed_revision_id` drops the revision and writes
  no record. Each stores who decided and when on the proposal. A revision of an earlier
  version is refused for `accept` with reason `proposed_revision_stale`; an id that names
  no pending revision answers 409 `no_pending_revision`; `proposed_revision_id` with
  another action, or without one for these two, answers 422 `proposed_revision_id`.
- `action=reject` marks the decision wrong: it is rejected at the content the person read,
  leaves search, and the decision extractor never mines it again from that quote (its
  edges are refused). `reason` (up to 500 characters) is kept only on the record and
  served only to writers, and with another action answers 422 `reason`; the row's
  `rejection_reason` says `marked wrong in review <review_id>`. A lock that refuses a
  delete refuses the mark (423) before any record.
  This is the one way to mark a mined decision wrong: `memory.reject` of a decision the
  extractor mined answers 422 `use_decision_review`.
- `action=withdraw` takes back the caller's own confirmation (the text stays as it is) or
  own mark, which reopens the decision (`reopened: true`); a mark still standing on an
  active decision, as a person's edit after it leaves it, is taken back with nothing
  reopened. A namespace admin's withdraw also reopens a decision another person marked
  wrong, or one no record says who rejected; its record holds `fields: ["as_admin"]` and
  the answer `as_admin: true`. An admin's withdraw takes back a mark the admin reads, and
  no withdraw reopens a decision while a mark the caller cannot read stands, which keeps
  it `rejected`. The same withdraw sent again answers as it did the first time, `reopened`
  included, and its audit row records the same: it reads whether the version its record
  was made on was `rejected`, under the Postgres memory authority in the journal while
  that version's publication is owed. A version its history no longer holds, or one the
  caller's labels no longer let them read, answers no reopen.

A mark or a reopen moves only the edges that name no privacy cause: an edge an erasure or
a retention keep stamped stays as it is, and the cascade still removes the decision.
`note` (up to 500 characters) is kept on the record and served only to writers.

Who may review:

- A writer of the decision's namespace confirms, corrects, marks wrong, accepts and
  declines any decision. Marking wrong a decision another person confirmed or edited, or a
  pinned one, needs a namespace admin (403 `admin_required`).
- A person who took part in the decision's item (a meeting's attendees, a conversation's
  or a thread's people) confirms that decision with read access. The item is the source
  that speaks for the decision, whose origin and quote it serves, which may be a later one
  than the source its row cites. Loom matches the emails and aliases tied to the person's
  account (an SSO account's email, or one linked to it through an invitation,
  [Membership and grants](../namespaces-and-sharing.md#membership-and-grants)) against the
  emails the item recorded, case ignored, and the person keys of those emails against the
  keys the item's participants carry and the key of whoever said the decision's outcome
  quote, so a participant the item names by a linked account rather than an email takes
  part too. A display name never matches. The record says `participant: true`. Correcting, marking wrong, accepting and declining still need
  write access; the refusal tells the participant to send the decision's link to someone
  who can edit there.
- A service account's confirm needs write access and is recorded as `process_checked`,
  which is not a confirmation. Only a person corrects, marks wrong, accepts, declines or
  withdraws.
- On a decision marked wrong, only its marker or a namespace admin acts, by withdrawing
  the mark (422 `marked_wrong` for anyone else); a withdraw with nothing of yours standing
  answers 422 `nothing_to_withdraw`.

`memory.get` and `memory.get_by_id` of a decision serve what the caller may do:
`review_actions` (`confirm`, `correct`, `reject`, `withdraw`, and with a pending revision
`accept` and `decline`), `review_refusals` (each closed action and its reason:
`writer_required`, `not_participant`, `no_participant_emails`, `admin_required`,
`person_required` or `proposed_revision_stale`), `review_kinds` (what the decision waits
for, as the queue names it), `proposed_revision` and
`review_refusal_text`, the sentence a person reads for each refusal. A `not_participant`
sentence names the caller's own verified email, so a person signed in under another
address knows to link it; no refusal names anyone else's email, and the op's own error
messages name none. `caller_participant` says whether the caller is on the participant
list, and `caller_review` the action of their standing review, the one their withdraw
takes back (`confirm` or `correct`, or `reject`: on a rejected decision, and on an active
one where their mark stands and no confirmation of theirs does). The meeting's emails are
read for this even when the meeting lives in a namespace the caller cannot read; nothing
else of it is served. A read that could not decide the actions offers none and names
`decision_trust: item_facts_unread` or `roles_unread` in `degraded`. A decision stored in
the namespace's derived shadow offers neither `correct` nor `accept`, and no refusal of
either, and its `review_kinds` never name `owner_inactive`: `decision.review` rewrites a
decision only beside its record in the namespace itself, so a correction of it, its dry
run included, or an accept answers 422 `label_too_wide` with `cause: record` and no
namespace named, as `memory.update_by_id` answers a revision of one, with nothing written.
A caller the row's label leaves out is answered the 404 of a decision that is not there. A
person's own kept version of a decision, which `memory.get` serves them when it is newer
than the shared one, offers and refuses no action and names no `review_kinds` or
`proposed_revision`: `decision.review` acts on the shared version. The actions are decided
on the source that speaks for the decision, so a failed read of a later document its quote
names offers none and names `decision_trust: item_facts_unread`.

Every review but a correction's dry run runs under the decision's review lease and
decides on the head it reads there: two reviews of one decision are ordered, and a review
whose decision changed while it waited answers 409. A correction whose decision was
deleted, before or during its write, answers the 404 of a decision that is not there
(`no decision with that id`); one whose writer has no live record with the decision still
there answers 404 `the decision has no live record to correct; read it again`; one whose
decision changed otherwise answers the same 409. Both 404s carry the `memory_id`. A
repeat writes no record and finishes any write an earlier attempt left undone. A mark
always beats a later write by the decision extractor; any other write after a review's
record (a person's edit, another path's reject) wins over it. The audit row
(`decision.review`) names the decision, the action, the record, whether the caller took
part, and for a withdraw whether it reopened the decision as an admin, for an accept or a
decline the `proposed_revision_id`, and for a correction's dry run `dry_run: true`; never
the reason, the note, a field's text or the decision's hashes, which the review's record
keeps.

| Surface        | Confirm, correct, mark wrong or withdraw                                                                                                                                                                                                                              |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Op             | `POST /v1/decision.review`                                                                                                                                                                                                                                            |
| MCP            | Not listed: only the person reviews, so an agent's call is refused with where the person does it.                                                                                                                                                                     |
| Python SDK     | `agent.decision.review(memory_id, "confirm", if_match_sha256=sha)`; `"correct"` with `outcome=`, `reasoning=`, `alternatives=`, `owner=`, `due=`, `decision_maker=`; `"reject"` with `reason=`; `"accept"` and `"decline"` with `proposed_revision_id=`; `"withdraw"` |
| TypeScript SDK | The generated op call for `decision.review`                                                                                                                                                                                                                           |
| CLI            | `loom review confirm\|correct\|reject\|accept <memory_id> --namespace <ns> --sha256 <hash> --apply`, `loom review decline ... --revision <id>`, `loom review withdraw ...`                                                                                            |
| Dashboard      | **Confirm**, **Edit and confirm…**, **Mark as wrong…**, **Withdraw my confirmation** or **Reopen**, and a proposed revision's **Accept…** and **Decline…** in the memory drawer and the Review queue's **Decisions** tab                                              |

`decision.review_queue` lists the decisions that wait for such a review, and those marked
wrong ([decisions that wait for review](../tasks-and-decisions.md#decisions-that-wait-for-review)):

| Surface        | List the decisions that wait for review                                                                                        |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| Op             | `POST /v1/decision.review_queue`                                                                                               |
| MCP            | Through `loom_op`; not listed under the `all` toolset.                                                                         |
| Python SDK     | `agent.decision.review_queue(participant_mine=True)`, `kind="proposed_revision"`, `marked_wrong=True`                          |
| TypeScript SDK | The generated op call for `decision.review_queue`                                                                              |
| CLI            | `loom review list --namespace <ns> --mine`, `--kind <kind>`, `--marked-wrong`                                                  |
| Dashboard      | The Review queue's **Decisions** tab, with its count; the memory drawer's confirmation label opens it on a decision that waits |

## A name a replaced decision was about

"Sessions live in Redis" becomes "Sessions live in Postgres". An older memory, "Export
`REDIS_URL` before the integration tests", was never linked to that decision, so no
[upstream note](../../concepts/memory.md#when-what-a-fact-rests-on-changes) reaches it.
`memory.get` and `memory.get_by_id` then answer `names_replaced`:

```json
"names_replaced": [{
  "name": "REDIS_URL",
  "about": "Redis",
  "change": "replaced",
  "changed_at": "2026-12-03T09:14:07Z",
  "namespace": "acme",
  "memory_key": "decisions/session-store",
  "memory_id": "…",
  "agent": "claude-code",
  "user_id": "-",
  "session_id": "-",
  "text": "Names `REDIS_URL`. A decision about Redis was replaced on 3 December: acme/decisions/session-store. Check this note before you rely on it."
}]
```

It says what happened, not that the memory is wrong. It changes no rank and hides nothing.
`memory_key` is the memory to open: the one that took the decision's place, or the decision
itself when its own text changed or it was set aside (`change: "set_aside"`). An answer
lists the three newest, and `names_replaced_more` counts the rest of the 20 newest it checks.
Both fields are left out when there is nothing to say, and a read of a `high` memory without
its value has neither.

**Where it shows.** The hits of `memory.search`, `loom_search` and `memory.for_file` carry the
newest mark alone in `names_replaced`, with a shorter `text`, and count the others in
`names_replaced_more`. The lines printed for an agent (`context.pack`, `loom_search`,
`memory.for_file` and the coding-agent plugins that print them) say it after the label and
before the memory's own text: "names `REDIS_URL`; a decision about Redis was replaced on 3
December (acme/decisions/session-store)". On a memory copied from outside Loom that sentence
is fenced with the text, since the names it quotes are text that writers chose: it opens the
fenced text on the lines of `memory.for_file` and `loom_search` and in the reader block of
`memory.search`, on every transport, and sits inside the fence of the section that prints it
in `context.pack`. In the dashboard, the memory's drawer has a line for each mark with a link
to the decision. The memories of a namespace that carry one are listed by
[`namespace.worklist`](../namespaces-and-sharing.md#names-of-a-replaced-decision-in-the-worklist),
`loom worklist --kind names_replaced` and the Review queue. `memory.ask`, a read for a past
time and the rows a search answers in `taken_up_results` carry none. A
[private note](../namespaces-and-sharing.md#private-notes) is marked by the decisions of the
team it is about, for its owner alone, and no list names it.

**When.** A decision, a preference or a memory tagged `constraint` that applies to the whole
namespace got another text, was superseded or was set aside, after the memory was last
written or confirmed. A memory with a `repo:` tag is marked by the decisions of its own
repositories and by those with no such tag. An undecided memory, one about a stated time,
and the types `episodic` and `experiment` are not marked, and a memory linked to the decision
has its upstream note instead. A memory stored in the namespace's derived shadow (a labelled
memory, or a person's kept version) is marked by the namespace's decisions as any memory is,
a kept version and the shared one at its key each by its own text.

**Which names.** Products, packages, services, commands, flags, variables and paths that the
old text used and the new one does not keep in force. The new text must say that the name is
gone, or bring a name of its own: a rewording that only leaves a word out marks nothing. The
memory uses the name when it writes it, or an identifier with it as a whole part
(`REDIS_URL`, not `RedisStore`), and does not say that it is gone. A name marks nothing when
more than 20 live memories of the namespace use it, or when another live decision, written
or confirmed after the replacement, still does.

**What clears it.** Undoing the replacement, deleting or redacting the decision, _Still
true_ (`memory.verify`) or a corrected text of the memory: each at the next read, because
the mark is computed at the read and never stored. A new replacement shows within about a
minute. A server process lists a namespace's replaced decisions at its first such read; one
that cannot be listed or confirmed in time leaves the marks out and names
`names_replaced_unread` in `degraded`.

A read looks up how the namespace uses at most eight names, and the process keeps each answer
for ten minutes. A memory that uses more of them gets the marks of the first eight, with
`names_replaced_unread` in `degraded`, and its next read looks up the names after those. The
same entry stands for a mark whose texts could not all be read; the other marks are served.
Of a page of hits, the first 20 of each namespace that use such a name are checked, and the
entry stands for the rest.

Replacements made before the upgrade count too: an older note can be marked at its first
read. _Still true_ or a corrected text clears it.

Not found:

- a product written in lower case with no backticks, unless Loom knows it as a tool, and an
  unknown one at the start of a sentence;
- GitHub, Kubernetes and other words that name too many things to point at one;
- a ban on one use: "never run Terraform on a laptop" keeps Terraform in force;
- "gone" said in another language than English;
- a memory imported after the replacement: it counts as written at its import;
- a decision that was moved to another key, or deleted with nothing in its place;
- a decision stored in the namespace's derived shadow: a labelled decision (one written
  from reads of other namespaces) or a person's kept version. The list is kept for every
  reader of the namespace, so it holds none;
- a replaced decision past the newest 4,000 of a namespace, or past the newest 2,000 that
  dropped a name (`loom.memory.names_replaced.cut`, in
  [telemetry](../observability/telemetry.md#retrieval-quality));
- a name past the first 4,000 characters of either text;
- in the hits of a search and in the lists, a name past the first 1,200 characters of the
  memory.

How often a mark is worth a look is measured on a labelled set:
[names a replaced decision was about](../../benchmarks/running.md#names-a-replaced-decision-was-about).

## Scrubbing history: `memory.redact`

`memory.redact(memory_id, version)` scrubs one historical version's text everywhere it is
copied, and every profile version a model built from the memory. It stamps `redacted_at`
and `redaction_reason`, and keeps the rows and their audit entries. Use it for a secret or
personal detail that leaked into an earlier version.

The reason it stamps is the call's `reason` and `redacted_by`, joined by `|`. Where the
call names a version an expiry anonymized, that version is scrubbed like any other and
keeps the reason the expiry stamped, which starts with the expiry's marker,
`expired:anonymize`: its `redaction_reason` stays as stored, the `|<expire_reason>` its
write gave included, and its `redacted_at` takes the call's time. A later copy of that
version (a delete's tombstone, for one) and a profile version built from the memory whose
reason starts with the marker are scrubbed with it the same way, at each call that reaches
them. The call's own `reason` and `redacted_by` are not written on such a version: the
call's audit row names the memory, the version and `redacted_by` as sent and keeps the
length of the `reason`; where the deployment keeps a governance journal, the call's record
in it names the token's actor, the memory and the version; and under the Postgres memory
authority the `loom.memory_redactions` row of the version the call names holds both for
the journal's horizon after the call. After a restore of the Postgres memory authority,
`loom reconcile` runs that redaction again where ClickHouse records it after the restore
point, with no reason and no actor ([restoring one
store](../../operations/backup-and-recovery.md#restoring-one-store)), and the row then
holds the time of the replay and neither. `memory.history` and `run.reliance` answer an
earlier version the expiry's version redacts with the `redacted_at` of the key's newest
version whose reason starts with the marker, so with the call's time once that version is
scrubbed; `memory.get`, `memory.bulk_get` and `memory.list` at another time answer each
version with its own `redacted_at`. A `reason` that starts with `expired:anonymize` is
refused: the marker is the expiry's alone.

| Where                                                                 | What happens                                                                                                                                                                                                                                            |
| --------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loom.memory`, `loom.memory_versions`                                 | `value` becomes `"[REDACTED]"`; `value_json`, `evidence`, `rejection_reason`, `entities` and `concepts` are cleared, and a set-aside note (its `set-aside-note:` tag) is dropped while every other tag stays.                                           |
| `loom.memory_embeddings`, `loom.memory_chunks`                        | Rows whose excerpt or chunk hash is not the live head's are deleted; the live head's rows stay.                                                                                                                                                         |
| `loom.derived_facts`                                                  | The operands a `memory.bulk_set` entry stated beside the redacted text at its key (its `derived` list) are deleted, by the content hash each one carries, and those stored with none; those of the key's other texts stay.                              |
| The user's profile versions built from the memory                     | Every version whose trace names the memory is scrubbed the same way, the live head included, with its key's derived rows.                                                                                                                               |
| `loom.shared`, a copy promoted from the key                           | Every version whose `value` is the redacted text becomes `"[REDACTED]"`, and its search rows are deleted. A live copy stays promoted until an admin demotes it.                                                                                         |
| The typed record of a decision, requirement, hypothesis or experiment | The record its record op wrote with a version this or an earlier redaction scrubbed is deleted from `loom.memory_records`, `loom.memory_record_versions`, `loom.memory_record_fields` and `loom.memory_record_conflicts`. The live head's record stays. |

Such a record holds the fields its version's text was built from, so it is deleted with
the version: `memory.record.history` of that record returns nothing. `records_deleted`
counts the deleted records the caller's labels admit, as a record read judges them: by the
removal entries each record carries, and by those of its writer's newest memory row at the
key. A record they hide is deleted all the same. It is 0 for any other memory. A later
call, a repeat included, also deletes and counts the records an earlier call kept for the
live head of that time. The redacted version row stays as the marker. A record and the row
its record op writes with it are stored in the namespace itself: a write of a decision's
or another kind's row under a label apart from the namespace is refused
(`label_too_wide`), a `memory.move` of one included, and so is a copy of one
(`memory.copy_to`, `memory.cross_promote`, a copy rule's run) whose label would store it
apart; a `namespace.restore` leaves such a row of its file out. A `memory.consolidate`
summary can store such a row in the derived shadow, where it pairs with no record. A
record goes with the version it was written with among the key's versions under the
target, found by its stamp and the text it states, once that version is redacted, by this
call or an earlier one, and is not of the live head's run of copies. The record of a
version no redaction scrubbed stays even when it states the redacted text. A record that
could be either of two versions with its text, an earlier one and a later one, goes only
once both are redacted. A record a person erasure emptied states no text and is paired
with the version it was written with by the stamp it was first written at, which the
erasure's rewrite keeps; it goes only with a call that names that version, or an earlier
one whose text that version copies, and a removal an earlier call left pending for it
waits for such a call. A record whose text no version under the target holds, written
beside a version stored in the derived shadow, goes only with a redaction of that version.
A version stored in the derived shadow keeps no record, so the count does not depend on
one the caller is not served. The key's other records keep every field; a conflict row
that named the deleted record goes with it, and so does a decision proposal built on it
(`loom.decision_proposals`), which holds the record with the changes its source stated. A
decision's lineage edges stay: their quotes are the source document's words, which the
decision cascade empties once the document is removed for privacy, and so does an erasure
of the document's writer or namespace.

A record under a schema named `requirement`, `hypothesis`, `experiment` or `decision` is
that kind's record here, whether Loom or a caller registered the schema
(`memory.schema.register`). It is also retired when a row of that kind at its key is
deleted and its own writer has no live row of that kind left there, whoever deleted the
row.

An operand counts in a search's count or sum while its key holds a live memory, whichever
version stated it, so a redaction deletes the operands stated beside the redacted text at
the key, matched by the content hash each operand carries, under whichever memory of the
key and whichever version they were stated. The operands follow the text, as the key's
search rows do: a version that holds the same text again after another text shares its
hash, so a redaction of either deletes the operands stated beside both. None is rebuilt,
and the operands stated beside any other text of the key stay. While the key's live head
still holds the redacted text (a pin or a touch copied it there, or the key was written
again with it), the redaction deletes no operand: they are the head's. Once the head holds
other text, a redaction of the copy that is left deletes them. An operand stored with no
hash, as a server one release behind writes it, is deleted with any redaction of its key
that deletes operands, one the live head stated included, since no column names the text
it was stated beside. It is stored again only by a `memory.bulk_set` entry that writes a
version of the key: an entry that restates the stored row unchanged writes none. The
operands are deleted before the version is stamped, so a redaction that fails there
stamps nothing. After an upgrade from a server that stored no hash, once every live server
process stores the hash, the `redacted_operand_sweep` worker deletes, at each key that
holds a redacted version, the operands stated beside a redacted text the key's live head
does not hold and, with any such text, the key's operands stored with no hash. It deletes
nothing else. No lock on the key holds it, as none holds a recorded redaction that is
replayed: each redaction was allowed when it was made, so a key whose live head a lock
holds loses its operands stored with no hash with the rest. A version whose reason, the
part of `redaction_reason` before its `|`, starts with `expired:anonymize` is an expiry's
marker and counts as none, and so does a profile version a builder folded, which a
redaction of a memory it was built from stamps while it deletes no operand at the
profile's key. Under the Postgres memory authority the worker starts once ClickHouse holds
the row of every version redacted while a server process that stored no hash could still
write; a parked delivery of such a version holds the start until it is sent (`loom
deliveries release`), and the worker's log names the org and namespace of one such
delivery. The worker reads each key once; a `memory.redact` of a version deletes its
operands whenever the version was redacted ([rolling
upgrades](../../architecture/rolling-upgrades.md#the-rules)).

A reviewer's reason can quote the value it rejects, so a rejected version that is scrubbed
loses its `rejection_reason` and stays `rejected`. That holds for the version the call
names, for the later versions of the key that copy its text and for the profile versions
it reaches. A version with other text keeps its own reason. A version that an earlier
build redacted still stores its reason
([rolling upgrades](../../architecture/rolling-upgrades.md#the-rules)), until the
redaction is made again: a repeat of `memory.redact` on the same `(memory_id, version)`
scrubs the named version again, and each copy or profile version it reaches that is
redacted and still stores a reason. `memory.history` returns no reason for a redacted
version, whatever is stored.

A set-aside note (`memory.set_aside`) is free text a person wrote about the row, so a
scrubbed version loses it and keeps its other set-aside tags. The live head keeps its
note, as it keeps its text: to take a note out of what is served, set the row aside again
with another note, or restore it.

- When a decision's row was revised without a new record (`memory.update_by_id`), the
  key's active record is the one written with the older version. Redacting that version
  deletes it, and the decision reads as a row without a record (`memory.chain` serves no
  `seed_decision` for it, `decision.outcome` answers 404) until it is recorded again.
- A record a caller wrote with `memory.record.write` under its own schema, or under the
  `decision` schema with a `memory_id`, is the caller's content, not a copy of a memory
  version: a redaction does not reach it. A record written under the `decision` schema
  with the decision's key and writer and no `memory_id` is read as the version's.
- A record `memory.set_from_messages` projected from a transcript is covered by
  [erasure](./retention-and-erasure.md#erasure), as its source transcript is: a
  redaction does not reach it.

Out of scope: tags, files, `content_sha256`, `loom.memory_evidence` (owned by erasure), the
lineage tables (ids and hashes only) and the entity graph. A shared copy is left as it is
while the live head holds the redacted text too (an edit reverted byte for byte).

- It refuses the memory's live head (`refused_head=true`): delete or rewrite the key
  first. A scrubbed live profile is left out of renders, packs and profile search until the
  worker rebuilds it.
- Both lock modes refuse it, on the memory's own key, under the target or its derived
  shadow, and on any profile key it reaches.
- It deletes cached `memory.ask` and `code.ask` answers and precedents that list the key or
  a shared copy's key (`cache_rows_deleted`, `precedent_rows_deleted`). As the
  [response cache](../../architecture/llm-architecture.md#response-cache) gives them, a
  cached `memory.ask` answer lists the keys of the rows of its ask's window and of the
  ranked rows the window leaves out: a memory's key is listed also when those rows hold
  only a chunk of its long value, its current-state observation, a session digest that
  compressed it, a derived aggregate that lists a fact derived from it, the note on code
  that moved, changed or went
  ([memories linked to code](../../concepts/memory.md#memories-linked-to-code)) where a
  line of it names the memory, a superseded row it replaced, in an ask that includes
  superseded rows, or a session passage whose extraction served that memory first. No
  answer is cached from an entity summary, which restates memories and carries none of
  their keys. A precedent lists the key when a hit of its window had the memory's key, or
  when a ranked row its window leaves out had it, or quotes or names the memory, as a
  cached answer lists such a row; none is stored for a window that holds an entity summary,
  or a hit that quotes or names a memory under another key (a chunk with a parent memory, a
  digest of memories it names, an observation, a derived aggregate, the note on code that
  moved, changed or went, a superseded row that names the row that replaced it) while no
  hit of the window has that memory's key. For a profile key it reaches, the deletion is
  org-wide: every user's profile has the same key, so it clears every cached answer and
  precedent in the org that lists that key, in every namespace. `cache_rows_deleted` and
  `precedent_rows_deleted` count the deleted rows of the memory's own namespace alone (the
  `memory.ask` answers and precedents asked there and the `code.ask` answers written from
  its memory): a row of another namespace that listed the key is deleted and not counted.
- The namespace is checked after the fetch, at `ADMIN`, the target's for a version stored
  in its [derived shadow](../../architecture/labels.md#one-current-version-per-key); a
  refusal answers `redacted=false`, not 403.
- A version whose label the caller does not read is scrubbed all the same, and answered
  `redacted=false`, as for a version that does not exist, whatever refuses or fails on
  the way, a policy that denies `memory.redact` included. Its answer carries no
  degradation note, and no `memory.redacted` webhook announces it.
- A version that does not exist answers `redacted=false` and scrubs nothing, no profile
  version included.
- It runs a synchronous `ALTER TABLE … UPDATE` on the two memory tables (and on
  `loom.shared` when a copy still holds the text) and a lightweight `DELETE` on derived
  rows: an administrative call.

Writes that race the redaction of a shared copy:

- a search row the embedding worker writes after the purge, from a stub it read before,
  stays until the next redact of the key;
- a promotion of the key loses its search row until it is promoted again;
- a demote that read the copy before the scrub writes its tombstone with the text, which
  stays until that version is redacted again.

A write that races the redaction of a decision's record: a `decision.record` of the same
key that lands while the purge runs can copy the record being deleted, as the superseded
row it leaves behind. A repeat of the redaction deletes that copy.

A redaction deletes the operands the table holds when it runs, judged by the live head
it read first. `memory.bulk_set` stores an entry's operands after its memory row, without
waiting for the table to take them: a repeat of the redaction deletes an operand stored
after it. An entry that writes the redacted text at the key again while the redaction
runs is not the head it read, so its operands go with the older copies'; only an entry
that writes a version of the key stores them again. Under the Postgres memory authority
the operands go before the authority checks the key's head, so a redaction it then
refuses because the head moved has deleted them.

A copy that a later promotion of its key replaced, and that `loom.shared` has since merged
away, is found in `loom.shared_versions`, the history of shared copies, and scrubbed
there, so a search at a past record time does not return it. A copy written before that
table existed and merged away since is in neither table and is not found. Cached answers
under a key other than the redacted one stay until they expire.

A copy whose value is `"[REDACTED]"` counts as one an earlier redact scrubbed, so a memory
that holds that text itself and was promoted loses its search rows to the next redact of its
key.

The profile reach and its limits are in [security](../../architecture/security.md#sensitivity).
To remove a person's data everywhere, use [erasure](./retention-and-erasure.md#erasure).

## Rolling a namespace back: `namespace.rollback`

`namespace.rollback(as_of)` re-inserts, for each key, the highest version at or before
`as_of` as the new head, or the version an `anonymize` expiry wrote of the key since
(below), and tombstones keys created after it. It tombstones a key whose version at
`as_of` such an expiry covers under the key's other name too (below). The rollback is
itself new versions, so it can be undone the same way, except for a key it set back to an
anonymized version and for a key it tombstoned whose value such an expiry covers. A
version it reinstates carries the `actor` of the version it reinstates, the tombstone of a
key it removes carries that of the version it was written over, and the rollback's audit
row names who rolled back ([who removed a memory](#who-removed-a-memory)).

- Dry run by default, reporting `reinstate`, `remove` and `sample`; `dry_run=false`
  applies it.
- `memory_keys` (up to 500) restricts it; `max_keys` (default 5,000) bounds the keys the
  caller sees change in one call, and `truncated` says to call again. The keys whose live
  row the caller does not read are written after the call to the last one (below). A key
  whose live row already holds what its version at `as_of` held, a delete then and now or
  a key an earlier rollback returned, is not planned again, so the same rollback sent
  again goes on from where the last one stopped. The exception is a key whose version at
  `as_of` an expiry under the key's other name covers (below): a live row that holds that
  version again is tombstoned.
- A key that holds, above `as_of`, a version that carries the `redaction_reason` of an
  [`anonymize` expiry](./retention-and-erasure.md#writer-set-expiry) goes back to the
  newest such version, in the name that stores it, not to its version at `as_of`: a read
  of the past answers every version at or below that one as its redaction marker. It is
  the version the expiry wrote, with its marker value, `redacted_at` and
  `redaction_reason`, or a version that kept the marker since, such as a delete of the
  anonymized row, which is written as a delete. So an `as_of` after the expiry and before
  such a later version sets the key back to the later version too. A key whose live row
  is that version is not planned. A key created after `as_of` is tombstoned as any other,
  and so is one that was a delete at `as_of` and written again since, whose anonymized
  version is of that later life. Every version stored at the key under the name counts,
  whoever it is kept for: a read of the past leaves another person's kept version out,
  and the rollback does not, as it takes the newest version at or before `as_of` for the
  key's version then whoever reads it. So where two people's kept versions are stored at
  one key, the key goes back to the newest version that carries the marker, and a caller
  who does not read that version sees the key go out of its reads (below). The version
  written becomes the key's newest anonymized version, so `memory.history` lists every
  version below it as its redaction marker, a value written between the expiry and the
  rollback included, and a later rollback to a time before it sets the key back to that
  version, not to the value. The rows stay stored. A key to reinstate whose live row an
  expiry anonymized after the plan read it and before a batch reads its live rows stays
  that row, and counts under `skipped_already_gone`. On ClickHouse alone, in a namespace
  the caller reads whole, an expiry that lands between a batch's read of its live rows and
  its insert is not seen and the planned version is written: the same rollback sent again
  sets the key back to the expiry's version. Under the Postgres authority that write is
  refused.
- A key of an agent, user and session is stored under two names, the namespace and its
  derived shadow, and an `anonymize` expiry writes its version under the name of the row
  it anonymizes alone, while a read of the past answers every version of the key at or
  below that one as its redaction marker under either name, for a reader of both names. So
  a key's version at `as_of` is not put back under one name where it holds text and the
  key's other name holds the version such an expiry wrote at or above it, at any `as_of`.
  That version put back by a rollback carries the expiry's `redaction_reason` too: it is a
  copy, edited after the time the expiry redacted at, and covers nothing above the version
  it copies, unless `memory.redact` named the copy since. A delete of such a version is
  not counted. Under that name the key is set back as a key created after `as_of` is: its
  live row is tombstoned and counts under `remove`, so no value written since `as_of`
  stays, nor a live row that holds the version at `as_of` again, such as a copy an earlier
  rollback wrote; a live row that is a delete already counts under `skipped_already_gone`,
  and the version at `as_of` itself, a live row unchanged since, is no change and stays.
  The expiry covers by version: a version stored above its own is not covered, whatever it
  holds. Under its other name the key is set back by that name's own history, as any key
  is. Every such version of the other name counts, whoever it is kept for, whatever its
  label and whoever reads it: a read of the past counts those under the names whose live
  row its reader reads, and the rollback counts every one, as the version put back would
  be read by every reader of its name. A version at `as_of` that is an anonymized version
  or a delete is written as any other, and a live row a person protected counts under
  `skipped_protected`, or, where it holds the version at `as_of` again, is left and not
  counted. Where the caller reads one row of such a key (below), a key whose live row
  alone it reads is deleted as a key created after `as_of` is, and one whose version at
  `as_of` alone it reads counts as coming into its reads, as any such key does, and its
  live row is tombstoned after the call. A key to reinstate that an expiry covers after
  the plan read it is left as it is and counts under `skipped_already_gone`, whoever the
  caller is: one that holds a live version with the expiry's `redaction_reason` above the
  version planned under its own name, or the version an expiry wrote at or above it under
  its other name, whether or not a value was written over that version since. The same
  rollback sent again sets such a key back as above. An expiry under the key's other name
  that lands after a batch read the key and before its insert is not seen, and the planned
  version is written: the same rollback sent again tombstones it.
- It covers the namespace's derived shadow too, where a memory with a label is stored, by
  the shadow's own history and within the same `max_keys`. A version it reinstates there
  comes back with the label entries, documents and kept entry it carried, so the readers
  who read that version read it again. Nothing the caller read is added to its label, and
  no row moves between the namespace and its shadow: each name's version of a key is set
  back by that name's own history, but for a version an expiry under the key's other name
  covers (above), and under the Postgres authority each version is read back as the
  authority holds it under the name that stores it.
- The shadow's history is read by the shadow's own
  [retention window](./retention-and-erasure.md#configured-retention): a row of the shadow
  keeps the retention of the name that stores it, its organization's default, else the
  table's, whatever the namespace sets. The `as_of` refusal still takes the namespace's
  window.
- [Evidence](#evidence-which-turns-a-fact-came-from) follows a memory's links by its id,
  and a turn a capture stored beside a labelled memory in the shadow is served to whoever
  reads the version that links it. So before it writes, a rollback retires the memory's
  links to the turns stored in the shadow wherever the version it puts back would serve
  one to a reader the live version does not: a version put back without an entry, a
  removal or a document the live version holds (one from before a kept revision, or
  before a revision whose capture read more namespaces), over a deleted live version, or
  over a live version of another memory. Links to the namespace's turns stay. A retired
  link is not brought back by a later rollback, and a person erasure still finds its
  turns. A retirement that fails stops the rollback at that batch, with nothing of the
  batch written. A batch refused before any of its rows lands, for a memory protected
  since, a live version that moved or a required suite, gets its links back. A memory
  deleted or erased since, or a live version written since under another label, has them
  retired again. None come back while an erasure of the organization other than a
  session's is queued, running or due a retry, or when the batch is cancelled before its
  write is refused; a batch cancelled while its links come back finishes checking them
  first.
- The call reports the keys of the shadow as the caller sees them. A memory kept for
  another person, or one whose documents' access lists refuse the caller, is a row it does
  not read; a row of a set it reads only on the rows it wrote is read when it wrote it.
  The keys of the namespace itself count the same way when a
  [lapsed removal](../../architecture/labels.md#lapsed-removals) the caller does not hold
  hides some of its rows: a row that carries the removal
  is a row the caller does not read. A key whose live row and version at `as_of` the
  caller reads counts as any key does. A key of which it reads one row counts as what it
  sees: under `reinstate` when it reads the version at `as_of` and not the live row, and
  under `remove` when it reads the live row and not that version, with `version_from` or
  `version_to` 0 in `sample` in place of the version it does not read. One that comes into
  its reads is counted wherever it falls and takes no place in `max_keys`, since whether
  it is written depends on the live row the caller does not read, so `reinstate` can
  exceed `max_keys`. One that goes out of its reads is a key created after `as_of` to the
  caller: it takes its place in `max_keys`, sets `truncated` and sorts with those keys,
  `sample` lists the keys in key order, and the call deletes its live row as it deletes a
  key created since, with a delete that carries that row's label. The version at `as_of`
  is not written back over it, then or after the call: the live row would then be one the
  caller does not read, so `memory.history` would list it nothing of the key, where it
  lists the delete of a key created since, and under the Postgres authority its audit rows
  would tell the two apart too. So the key stays deleted to the readers of that version
  until an administrator who reads it sends a rollback to the same `as_of` that names the
  key in `memory_keys`, which writes that version back. `memory_keys` matches by key
  alone, so that rollback also sets back the key under every other agent, user and
  session, in the namespace and its shadow, wherever it changed since `as_of`. A reader of
  that version without the administrator role cannot run the rollback, and no other op
  writes that version back.
- While the caller's label scope hides rows it may read, a rollback answers 503
  `label_state_unavailable` and plans and writes nothing, a dry run as an applied one,
  since it would delete a key whose version at `as_of` is one of those rows where a whole
  read sets it back, and write a key whose live row is one of them back to its version at
  `as_of` even when the caller does not read that version, so that `memory.history` would
  later list that row ending with no delete. The scope hides such rows while the removals,
  the shadow's label sets, a grant that decides what the caller reads or an item's access
  check could not be read, or a check of them could not verify: send the rollback again.
  It hides them too while the organization holds more removal entries than
  `label_removals_max`, the shadow more label sets than one read loads (50,000), or the
  shadow's label sets that carry items and whose entries the caller holds number more than
  1,000 or hold more than 20,000 item rows. The rollback is then refused again until the
  organization holds fewer removal entries, or the shadow fewer such label sets or item
  rows, and the message names the bound; only `label_removals_max` is a setting an
  operator can raise. The refusal is decided from the label state alone, before any memory
  row is read: rows the caller does not read move it only by the label sets they add to a
  bound's count.
- In the shadow, and in the namespace when the caller's reads of it leave rows out, the
  call writes a key, to delete or to set back, only over the live row it read: a live row
  written since, whatever its label, is left and counts under `skipped_already_gone`;
  `sample` and `held` do not name the key; and no required suite, blacklist pattern or
  deletion check judges the key by it. Under the Postgres authority that covers a write
  committed before the call that ClickHouse did not hold yet when the call read the
  history. A live row written while the call writes its batch, protected since that read
  or, for a set-back, deleted since, is left the same way: the batch reads its live rows
  again and leaves that key, and the call goes on. When a batch's live rows keep changing
  past `LOOM_PG_ADMISSION_ROUNDS` reads, or, under the Postgres authority, when the
  organisation's blacklist or grants change while a batch is written, the call stops with
  503 `ADMISSION_CONTENDED`: the batches before it stay, the audit row records what was
  written with `completed: false`, and the same rollback can be sent again to finish it.
- A key whose live row the caller reads is a delete over a version at `as_of` it does not
  read is gone already, as a key created after `as_of` and deleted since is: it counts
  under `skipped_already_gone`, takes no place in `max_keys` and is not written.
- A key of which the caller reads no row, or only a deleted version at `as_of`, changes
  nothing it reads. Such a key is in no count and not in `sample`, `held` or `held_total`,
  takes no place in `max_keys`, sets no `truncated`, and no version of it decides whether
  `as_of` predates the history. The call's audit row counts the keys the caller sees
  change, so a rollback whose only changes are such keys writes no audit row of the call.
- With `dry_run=false`, every key whose live row the caller does not read, those that come
  into its reads among them, is written once the call has answered, apart from it and
  without the bound of `max_keys`: a range of 5,000 live rows' keys at a time in key
  order, each range's history read once, until none is left, as their live rows stood when
  the call was made. One such pass of a namespace runs at a time across the deployment. A
  pass of a rollback made before one without `memory_keys` whose pass was already spawned
  writes nothing, and a pass still running when the pass of a later rollback without
  `memory_keys` is spawned stops at its next page; a rollback with `memory_keys` writes
  only the keys it names and stops no pass. A key written after the call is left as it is,
  whoever wrote it, so what an earlier rollback's pass writes after a later rollback was
  made stays at the earlier instant: until the later rollback's pass records that it is
  the newest, and in the page it is writing then, or, when the later rollback names keys,
  those keys whenever a pass of an earlier rollback reaches them, whether running then or
  started later. Sending the later rollback again once the earlier pass has ended returns
  them; nothing tells when that is. A key whose version at `as_of` is a delete the caller
  reads is written as a delete of its live row, under that row's label, so the caller is
  listed nothing of a key it was not told of. A key that a required suite holds, that a
  blacklist pattern or a deletion refuses, or whose live row only a person may change is
  left as it is, and a write that fails leaves the rest of its page, the keys it did not
  write, as they are; the call answers and audits the same, and a key that comes into the
  caller's reads is counted as planned. These writes leave an audit row of their own, with
  `apart: true`, that counts the keys written, those a check `left` and those whose live
  row turned protected since (`skipped_protected`), says whether the pass read every key
  and wrote every page it read (`completed`), and carries the label of every row written,
  left or kept and every row under them, so only a reader who reads all of them is served
  it. When they stop before they count any key, because a read failed, every batch failed,
  the writes of a later rollback of the whole namespace started first, the server shut
  down or, under Postgres, their wait for publication (below) ran out, the server logs it
  and their audit row says `completed: false` with every count 0, a row no reader is
  served, since what stopped them can turn on rows the caller may not read. A server that
  shuts down while they run stops them after a few seconds and logs the namespace and the
  instant: send the same rollback again to write the keys left. Sending the same rollback
  again writes no key twice: a key already at its version as of the instant is not planned
  again. A key whose rows the caller stops reading between the plan and the answer is
  counted and not named, in `sample`, `held` or a refusal.
- Under the [Postgres authority](../../architecture/storage-authority.md) the call first
  waits until ClickHouse holds the committed writes it reads, within one wait for the
  namespace and its shadow together, and answers 503 `PROJECTION_BEHIND` when they are not
  there in time. In a namespace or shadow whose rows the caller may not read whole, it
  finds what it waits for in one read of at most 1,000 rows, each a write still to be
  published or, on self-managed replicas, the marker of a published write not yet shown on
  every replica, and answers 503 when there are more. There it waits for no write to a row
  the caller does not read, and for no write to a table a rollback does not read, such as
  a captured chunk, so such a write does not make it answer 503; each write to a row the
  caller does not read that is still to be published is still looked up by that read. A
  namespace the caller reads whole is waited for whole: on self-managed replicas a
  captured chunk written there can still hold the call or make it answer 503. A write to a
  row the caller does not read that was committed before the call, at a key the caller
  sees change, and that ClickHouse does not hold yet, leaves that key as one gone already
  (above). The writes made after the call first wait, up to a minute, for every committed
  write to the namespace or shadow they write, and write nothing when that wait runs out.
- An applied rollback's `Server-Timing` has no `ch` or `pg` part, and its ledger row no
  statement figures: the apply reads each live row again as it writes, whatever label a
  row written since the plan carries.
- The `embedding_worker` re-embeds reinstated heads.
- The instant is inclusive to the microsecond: a rollback to the recorded time of a
  version keeps that version.
- An `as_of` older than the namespace's retained history, or in the future, is refused.
  So is one before the start of the
  [retention window](./retention-and-erasure.md#configured-retention) in force: no
  version from before it is retained, and the refusal names the earliest instant
  accepted. Both answers are the same before and after a merge removes the versions
  past the window.
- A key older than the retention window in force has no retained version: the plan reads
  none of its versions, whether or not a merge has removed them, and leaves the key as it
  is. A window that was lengthened or cleared no longer covers the keys whose history it
  removed: the plan lists such a key under `remove`, so read the dry run first.
- The plan tests the window on the `created_at` a row carries, which is not always the
  time the row reached the namespace. A row that `namespace.restore` or an import wrote
  keeps the `created_at` of its source, and a head that a rollback reinstated from an
  earlier life of its key keeps that life's. Once such a `created_at` is older than the
  window, the plan leaves the key when the history retains no version of it at or before
  `as_of`, even when it reached the namespace after `as_of`; with a retained version, the
  plan reinstates that version over a head written after `as_of`, and leaves a head
  written at or before it. The dry run shows what the plan holds.
- Where a [regression suite is required](../regression-suites.md#require-passing-results),
  the dry run lists in `held` the reinstated keys the suite holds, up to 50 in the plan's
  order, each with its suite, revision, state and the `content_sha256` to record results
  under, and counts them all in `held_total`. A key is held when the version it goes
  back to would serve text the key does not serve now and the suite has no passing
  results for that text at its current revision. A version that comes back as a
  deletion, a redacted version, a version whose text the key already serves and every
  removal are never held. Nor is a version of the derived shadow whose text the
  namespace's live row of the same key serves, but only when the caller reads that row:
  one a removal it does not hold hides from it leaves the key held, so `held` tells it
  nothing of what that row holds.
- `dry_run=false` with any held key answers 409 `CHECKS_REQUIRED` with the same `held`
  and `held_total`, and writes nothing: no memory, no audit row. Three ways on: record
  passing results for each listed hash with `knowledge.suites.submit_results`, turn the
  suite's requirement off, or roll back the keys that are not held by naming them in
  `memory_keys`. The hash of a memory graded `high` is not listed (`""`): read it from
  the key's newest version at or before the instant, with `memory.history` and its
  `until`. The key's live row holds another text and another hash.
- A requirement published while a rollback is being applied stops it at the batch of
  500 keys that holds a covered key, with the same 409. The batches before it stay, the
  audit row records what was written with `completed: false`, and the same rollback can
  be sent again: its dry run lists the held key.
  For a key of the derived shadow, that batch's check compares the row with the
  namespace's live row of its key whatever its labels, so whether it stops can follow a
  row a removal hides from the caller; so can a namespace row written over the one the
  dry run read before the shadow's batch lands.
- When the suites cannot be read, the dry run and the apply answer 503.
- `dry_run=false` on a plan that would reinstate a text the namespace refuses answers
  422 before its first batch and writes nothing: `BLACKLISTED` for a text a blacklist
  pattern matches, `VALIDATION_FAILED` with `reason: "forgotten"` for a text the
  namespace's writers deleted. A deletion that lands after that check refuses the
  batch that holds its text, with no row list. When a blacklist sweep deleted memories of
  a batch after that check, the rows to write over those memories are checked again, and
  a text a pattern matches refuses the batch, which lists only the refused rows among
  them. Under Postgres a change of the patterns since the check also stops the next
  batch, with 503 `ADMISSION_CONTENDED` when that second check refused nothing. The
  batches before it stay, and the audit row records `completed: false`. The refusal lists
  the refused rows in `refused_rows`, up to 50 in the plan's order, each with its
  `memory_key`, `agent`, `user_id` and `session_id`, and counts them all in
  `refused_rows_total`, as a
  [refused restore](#snapshots-namespacesnapshot-and-namespacerestore) does. Roll back
  the other keys by naming them in `memory_keys`. It names keys, so a key with a refused
  row is left as it is under every agent, user and session. It takes up to 500 keys: a
  plan of more keys takes several calls with the same `as_of`, each naming other keys.
  A key's move is read from that key's versions alone, so the calls together make the
  changes one call would, and each call that writes leaves its own audit row. The
  dashboard's rollback sends no `memory_keys`: repeat a rollback refused there through
  the API or with `loom call namespace.rollback`, with the keys named.

```bash
curl -sX POST http://localhost:7777/v1/namespace.rollback \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local","as_of":"<YYYY-MM-DD>T09:00:00Z"}' \
  | jq '{reinstate, remove, truncated, sample, held, held_total}'
```

## Snapshots: `namespace.snapshot` and `namespace.restore`

`namespace.snapshot` exports a namespace's curated state as JSON: every memory row with
`version`, `content_sha256`, `actor`, `source_class`, validity and attestation columns,
the per-type configuration, the grants, and up to `include_audit_tail_n` recent audit
rows (default 1,000). `include_embeddings` is false by default, so the target re-embeds
under its own model.

`namespace.restore(target_namespace, payload)` writes the payload back as version rows.
It is idempotent on `snapshot_id` (a rerun answers `restored=false`). It restores into a
fresh namespace (the caller, or a delegated token's creator, becomes admin; refused for a name with no row that already
holds data or grants, unless the caller already administers it) or one the caller administers;
`rebind_agent` reassigns every row's writer. Restored rows are `imported`.

A restore is audited under its target by two `namespace.restore` rows. The op's own row
keeps the snapshot's id and counts and names no namespace but the target. The row the
restore writes for what it stored names where the snapshot was taken, in `source_org` and
`source_namespace`, as the payload says it: `audit.list`, `erasure.export` and a snapshot's
audit tail answer `source_namespace` only to a caller who reads that namespace, and a
snapshot of another org blank, with `source_org`, to every caller ([reading the
trail](../observability/audit.md#reading-the-trail)). A namespace the restore creates is
described as `Restored from a snapshot`.

Under the [Postgres authority](../../architecture/storage-authority.md) a restored JSON
memory hashes as the text it serves. The restore keeps the hash and the attestation stored
with each row, and a row verified on ClickHouse carries the hash of the object as ClickHouse
renders it. Where the text has another hash (it holds a whole float or a null member, say),
`memory.get` answers `verification: "stale"`, and `memory.set` counts the same text as a
changed one, until a person verifies the memory again or writes its value again.
`namespace.rollback` does the same for a version it reinstates.

A restore keeps every memory's id, since links, supersession and duplicate pointers in
the payload name memories by it. A restore into another namespace of the same
organization therefore leaves each id held by two namespaces, and it writes the source's
grants on the copy, so the people who reach the source reach both. An operation
addressed by the id alone names no namespace: `memory.get_by_id`, `memory.update_by_id`
and `decision.review`, and `memory.verify` and `memory.apply_everywhere` called with a
`memory_id`, which read their `namespace` only with a key. For a caller who reaches both
namespaces it answers as for a missing memory (`found: false`, `updated: false`,
`reason: not_found`, a 404 for a review) and chooses neither row; a caller who reaches
one of them is served that one. Address such a memory by namespace and key (`memory.get`,
`memory.update`, `memory.verify`).

Deleting the copy with `namespace.delete`, or [erasing](./retention-and-erasure.md#erasure)
it, ends this. A soft-deleted namespace holds no memory id, so the id answers from the
source again: at once on the server process that served the delete, and on every other
process once its read of the organization's namespaces expires. That read lasts 30
seconds; under the Postgres authority each process hears the delete instead, and one that
missed the notice keeps its read for up to `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS`
([cache generations](../../architecture/storage-layout.md#cache-generations)). The
deleted copy's own rows are read by namespace and key, and `namespace.register` with
`active=true` brings the copy back, and with it both holders of each id, reaching each
process as the delete does. An id read in the copy while it is soft-deleted, or after it
is brought back in a process whose read has not expired, names the source's memory when
it is sent by id alone (a missing one for a caller who does not reach the source), so
`memory.update_by_id` with it revises the source's row: write the copy's row by namespace
and key (`memory.update`).

A restore into a namespace with a
[required regression suite](../regression-suites.md#require-passing-results) is refused
whole, with 409 `CHECKS_REQUIRED`, while the suite has no passing results for a text the
payload would newly serve under a covered key. The refusal lists up to 50 held keys in
`held`, each with the hash to record results under, a memory graded `high` included,
counts them all in `held_total`, and changes nothing: no memory is written, a
soft-deleted target stays inactive, no grant is written and the `snapshot_id` is not
recorded. Record the results and send the same payload again. Text a key already serves
is not held, and a namespace the restore creates has no suite.

A restore is refused whole, with 422, while the target refuses the text of a row:
`BLACKLISTED` for a text a [blacklist pattern](./conflicts-and-refusal.md#refusal-the-blacklist)
matches, and `VALIDATION_FAILED` with `reason: "forgotten"` for a text the target's
writers [deleted](./retention-and-erasure.md#delete-is-not-erase). Either refusal lists
the refused rows in `refused_rows`, up to 50 in payload order, and counts them all in
`refused_rows_total`. An entry names the row as the restore would write it: the
`memory_key`, `user_id` and `session_id` the payload holds for it, and its `agent`, which
is `rebind_agent` when the restore sends one. A deleted text is refused for the rows of
the user whose row held it, so under one key and agent the row of one user can be refused
and the row of another written. A row the payload holds more than once is listed once and
counted each time. The refusal serves no value, and of the patterns it names only the one
that matched the first listed row. No memory is written and the `snapshot_id` is not
recorded: take the listed rows out of the payload and send it again. A deleted text is
found after the target's namespace row and the caller's admin grant are written, so a
namespace that restore created or reactivated stays. A payload whose values are too long
to check against the regex patterns in one request is refused as one such value is, with
no row list.

### Per-item memories in a snapshot

A memory whose label carries a document read through its own access list, or that is kept
for one person, is a per-item memory. `namespace.snapshot` is a bulk read, so
`include_per_item` decides which of them the payload holds in `labelled_memories`, each
with its entries and its `items` (the mirror and source URI of each document):

| `include_per_item` | What `labelled_memories` holds                                                                                                                                                                                                                    |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| absent or `"own"`  | the per-item memories the caller wrote                                                                                                                                                                                                            |
| `false`            | none                                                                                                                                                                                                                                              |
| `true`             | every one the caller's access check admits, except those of another writer that carry a document of a collection whose `bulk_per_item` limit refuses the caller ([per-item limits](../namespaces-and-sharing.md#per-item-limits-of-a-collection)) |

`memories` holds every other memory the caller reads. The answer's `applied` entry counts
what the payload leaves out of the per-item memories the caller could read by the
documents they carry, each document once however many memories carry it, and a memory
kept for a person that carries none as one; under a `bulk_per_item` limit it counts the
documents the limit refuses. `kept_left_out` counts the memories kept for a person that it
does not hold, the caller's own included when they are left out. Those memories stay in
the namespace, and no restore of the payload brings them back. The audit tail leaves out
the documents a write cited.

Where the deployment has a sealing root (`LOOM_SEALING_SECRET` or `LOOM_SEALING_KMS_KEY`),
each row carries a `seal`, a keyed hash of the row as the snapshot served it, with the
payload's org and source namespace. `version_text` carries the exact version, which a
JavaScript client rounds as a number. The seal covers that field and not `version`, and
any other change to the row breaks it.

`namespace.restore` decides the label of each row before it writes any:

1. A row whose `memory_id`, version and text match a stored version of the organization,
   in a namespace the caller administers, is stored with that version's entries, removals
   and documents. The payload's entries are not read. A file an earlier release took has
   no `version_text`; when a JavaScript client saved it, each version was rounded, and the
   row matches the stored version of its text nearest that number.
2. Otherwise, a row whose seal verifies under the deployment's sealing root, or the
   previous one, is stored with its own entries and documents.
3. Any other row is written as the caller's content. Its namespace entries and removals
   are kept and its documents dropped, and what the caller read labels it as it labels any
   write of that text into the target. A person entry of the caller's own stays. A row
   that only another person reads, kept for them or not, is not written.

`counts` names the rows of the third kind when there are any: `written_as_content`, of
them `kept` (kept for the caller) and `labelled` (labelled by what the caller read), and
`skipped_foreign_person`. A kept or labelled row carries the tag `restored:<snapshot_id>`,
so the Memories list can show them. A decision's, requirement's, hypothesis's or
experiment's row, or one tagged a decision, whose label from any of the three would store
it apart from the namespace is not written, since its typed record is stored in the
namespace, and nor is such a row that matches a stored version the caller does not read,
wherever that version is stored; `skipped_kind_row_apart` counts those. Save such a row's
text with `memory.set` under a type of no kind and without the `decision` tag. A restore
answers 503 when a grant, the sealing root, the caller's reads or the label state cannot be
read, and writes nothing.

A restore that matches a file's memories to stored versions has no `ch` or `pg` part in
its `Server-Timing`, and its ledger row no statement figures: the match reads versions in
every namespace of the organization, those the caller cannot read included.

During a rolling upgrade, a replica of the earlier build can answer a restore. That build
does not read `labelled_memories`: it restores the rest of the file, answers
`counts.memories` equal to the file's `memory_count` alone, and records the restore as
done ([rolling upgrades](../../architecture/rolling-upgrades.md#the-rules)). Restoring the
same file into that namespace again then answers `restored: false`, and its per-item
memories stay out. Once the upgrade is complete, restore the file into a new namespace.

In the dashboard, **Health → Repairs** downloads a snapshot with `include_per_item:
false`, shows how many memories the file leaves out, and saves the file without `applied`
and `kept_left_out`. A restore there shows its counts, with a link to the restored
memories in the Memories list when some were kept or labelled; a kept one is shared by
publishing it from that list.

A snapshot is not a deployment backup; see
[backup and recovery](../../operations/backup-and-recovery.md).

## Stewardship

Use a recurring review for information that people still act on and that can go out of
date. For example, a support team might check its refund policy every 90 days. A summary
of one support call rarely needs another review.

In **Review queue → Browse → Owners & review dates**, a namespace admin selects **Add for review**,
finds the shared memory or document and chooses the owner and interval. The same settings
are in the item's **Owners & review dates** menu. Saving an interval adds that item to
the queue. Age, use and conflicts never add items automatically. A backup owner covers
items already on the list when their owner cannot act.

Search by any part of a document's path, in any case, or by words in the document.
For a memory, check the writer and preview before choosing. A default writer and an
unnamed writer can hold different memories with the same key.

The first review is due immediately. A signed-in writer or admin selects **Review** to
read the content and confirm it, request a correction or ask for evidence. Confirmation
starts the interval. A content change calls for another review. **Review history** shows
who reviewed the item and when. It shows a document's revision or the time a memory
version was written. Expand that time for the exact version number. The reviewer can differ
from the owner. The review state changes nothing about how Loom serves, ranks or expires
the item.

An agent can call `stewardship.list` to find work and `stewardship.get` to read its history.
For a memory, carry both the key and the writing agent into `memory.get`. For a document,
use the source URI with `knowledge.get`. Compare the content with its source and show the
person what needs checking. Only a person can record the review. An agent with admin
access can preview an assignment with `stewardship.assign` and `dry_run: true`.

| Operation            | Role   | Answers                                                                                          |
| -------------------- | ------ | ------------------------------------------------------------------------------------------------ |
| `stewardship.assign` | admin  | Name the steward and the interval of a memory or a document, or the fallback.                    |
| `stewardship.review` | writer | Record a person's review of the content they read. It changes no value.                          |
| `stewardship.list`   | viewer | The namespace's items under stewardship you may read, those needing attention first, and counts. |
| `stewardship.get`    | viewer | One target's assignment, state and newest reviews.                                               |

```bash
loom call stewardship.assign namespace=<ns> target_kind=memory target_key=glossary/sla \
  agent=<agent> steward=ana@example.com review_every_days:=90
loom call stewardship.list namespace=<ns>
```

From a terminal, `loom stewardship list --namespace <ns>` (`--mine`, `--problems`),
`loom stewardship show --kind memory <key> --agent <agent> --namespace <ns>`,
`loom stewardship assign --kind document <source_uri> --namespace <ns> --steward <account> --every <days>`
and
`loom stewardship review --kind memory <key> --agent <agent> --namespace <ns> --result confirmed --sha256 <content_sha256>`
do the same; `assign` and `review` are dry runs until `--apply`, and
`loom reports file --namespace <ns> --kind incorrect --target-kind memory --target-key <key> --problem "<text>" agent=<agent> target_version=<version_text>`
files the report a correction request needs.

A memory target is addressed by the row's agent and key: `agent` is the agent that wrote
the memory, as `memory.list` returns it. `loom call`, the Python SDK and MCP send the
caller's own agent on a call that leaves `agent` out, which names another row, and an
assignment of a key that agent does not hold answers 404. If `loom stewardship list`
shows `''` in the writer column, pass `--agent ''` to open that memory. In a report
command, keep the empty `agent=` field. A dash names a different writer. The namespace
target is one row whatever `agent` the call carries.

A document target is `target_kind=document` with the document's `source_uri` as
`target_key`; `agent` is not read. It names a document of the namespace itself, the kind
every reader of the namespace sees. A document that belongs to one user takes no steward
and answers 404, as a missing one does. A shared copy from a
[connected source](../knowledge.md#document-sources) can have an owner when the namespace
stores the copy. A copy stored only in a source mirror can appear in `knowledge.list` but
answers 404 on assignment. Edit a synced document at its source.

```bash
loom call stewardship.assign namespace=<ns> target_kind=document \
  target_key=handbook/refunds.md steward=ana@example.com review_every_days:=90
```

A steward is a Loom account that holds a direct grant of writer or above on the
namespace, or `group:<id>` of a live group with a member. The picker lists people
from Members. For a team that rotates reviews, enter the ID of an existing group
provisioned through SCIM, for example `group:support`. A group names the team.
Members need their own access to review from the full list. Only the backup owner
sees the group’s items under Mine. A role carried only by a token
is not a grant: give the account one with `grants.create` first. `target_kind=namespace`
names the fallback steward, a person who answers for every item whose own steward cannot
act. The interval is 30 to 730 days; `review_every_days:=0` ends stewardship of the
item. A namespace holds at most 500 items under stewardship, memories and documents
together. The limit counts the items whose memory or document your label scope hides
too, so an admin refused at it can be listed fewer than 500.

`dry_run:=true` judges an assignment and writes nothing: the answer is the one the call
would get, with `dry_run: true`, and so is a refusal, such as the 422 for a steward who
holds no grant. `loom stewardship assign` without `--apply` sends it and prints the
change, or that `--apply` would change nothing, or that refusal with exit 1. A server
that does not list `dry_run` among the fields of `stewardship.assign`
(`ops.capabilities`) does not judge an assignment without storing it, so the command
sends it nothing, says so and exits 2.

Each item carries a `state`, the first of these that holds, and a `problem` when its
steward cannot act:

| `state`                | Meaning                                                     |
| ---------------------- | ----------------------------------------------------------- |
| `missing`              | The item has no content a steward can review.               |
| `never_reviewed`       | Nobody has reviewed it.                                     |
| `out_of_date`          | The content changed after its newest review.                |
| `correction_requested` | The newest review asked for a correction.                   |
| `needs_evidence`       | The newest review asked for evidence.                       |
| `overdue`              | The interval has passed since the newest confirming review. |
| `due`                  | The interval passes within 14 days.                         |
| `current`              | Reviewed, unchanged and inside the interval.                |

| `problem`          | Meaning                                                                |
| ------------------ | ---------------------------------------------------------------------- |
| `unassigned`       | The item has no steward.                                               |
| `steward_revoked`  | The steward can no longer sign in.                                     |
| `steward_no_grant` | The steward holds no direct grant of writer or above on the namespace. |
| `group_inactive`   | The steward is a group that no longer exists or has no member.         |

`responsible` names who should act: the steward, or the fallback steward when the
steward is a group or has a problem. `stewardship.list` takes `state`, `problems_only`
and `mine` (the items the caller is responsible for) as filters; its `counts` cover
every item the caller is listed, whatever the filters. `counts.nobody_to_act` is the
number of items that have a state and nobody responsible: no steward that can act and
no fallback steward that can. A document's item carries `open_marks`, the open marks on
its sections
([stale documents](../living-documents.md#the-stale-list)): null for a memory and when
the count could not be read, which the answer's `degraded` names as
`open_marks_unread`. To a writer of the namespace it also carries `open_drafts`, the
agents' drafts of the document that wait for review
([reviewing drafts](../living-documents.md#reviewing-drafts)): null for a memory, to a
viewer, and when the count could not be read (`open_drafts_unread`). A namespace that
named a reminder inbox gets a
[weekly reminder task](../../architecture/stewardship.md#reminders) while an item
waits; it also counts the namespace's document sections to recheck.

An item reads `missing` when its memory was deleted or renamed, was superseded,
rejected or left as a proposal, is a duplicate of another row, is of high sensitivity,
or is longer than 16,384 bytes; store a longer text as a document. A rename detaches the
steward, because the assignment names the key: assign the steward to the renamed key and
end the old item.

A document's item reads `missing` when the document was deleted, belongs to one user, or
its row holds no content hash; write such a document again to give it one. A document
moved to another namespace (`knowledge.move`) detaches the steward as a renamed memory
does: the assignment names the `source_uri` in the namespace it was made in.

An item whose memory or document your label scope hides
([labels](../../architecture/labels.md#reading-labelled-rows)), such as a summary a bot
derived from a namespace you cannot read, is not listed to you and is in none of the
counts, while it lives and after it is deleted or renamed. `stewardship.get` answers
`found: false`, `stewardship.assign` answers 404 as for a key nobody holds, and
`stewardship.review` answers 422 as for an item not under stewardship. Under ClickHouse
with a memory retention window set, a deleted memory's rows leave when the window
passes, and its item then reads `missing` to you. A reader of the label sees the item
as usual, except that a document stored in the namespace's derived shadow, and under the
Postgres memory authority a memory stored there, reads `missing` to a reader of its label
([stewardship](../../architecture/stewardship.md#how-a-state-is-derived)). The audit row
of an assign or a review of such an item names its key, so `audit.list` lists it only to
the readers of the label, the same way
([audit rows of labelled rows](../../architecture/labels.md#audit-rows-of-labelled-rows)).

### Recording a review

A review is three calls: list what is yours, read the content, record what you found.

```bash
loom call stewardship.list namespace=<ns> mine:=true
loom call memory.get namespace=<ns> agent=<agent> memory_key=glossary/sla
loom call stewardship.review namespace=<ns> target_kind=memory target_key=glossary/sla \
  agent=<agent> result=confirmed if_match_sha256=<content_sha256>
```

`if_match_sha256` is the `content_sha256` that `memory.get` returned with the text you
read. A memory that holds other content answers 409 `PRECONDITION_FAILED` with
`current_sha256` and records nothing: read it again and review what it says, never the
returned hash unread.

A document is reviewed the same way, with `knowledge.get` as the read:

```bash
loom call knowledge.get namespace=<ns> source_uri=handbook/refunds.md
loom call stewardship.review namespace=<ns> target_kind=document \
  target_key=handbook/refunds.md result=confirmed if_match_sha256=<content_sha256>
```

The hash covers the document's title and its extracted text, in Unicode NFKC form with
every run of spacing and line breaks counted as one space. The description, the tags and
the bytes of the original file are not part of it. So an edit to spacing or line breaks
alone keeps the review, and so does a sync that writes the same title and text again; an
edit to a word of the title or the text makes the item read `out_of_date`. The review
covers the text `knowledge.get` returned and nothing the extraction did not read: when
the answer's `coverage` names failed or lost parts, the original file holds content the
review does not cover. An answer with no `content_sha256` has nothing to send, and the
document takes no review until it is written again.

When a document's text is stored again after its review and still has the reviewed
hash, the review stays as it is and the item carries `rewritten_since_review: true`;
the **Owners & review dates** tab marks it **Text stored again since the review**, with a link to the
document. The next review clears the mark
([what sets it](../../architecture/stewardship.md#text-stored-again-since-the-review)).

`result` is one of:

| `result`               | Records                                           | Also                                         |
| ---------------------- | ------------------------------------------------- | -------------------------------------------- |
| `confirmed`            | The content is still right.                       | Attests the memory, as `memory.verify` does. |
| `correction_requested` | The content needs a correction. It holds no text. | Removes a live attestation of that content.  |
| `needs_evidence`       | The content needs a source. It holds no text.     | Removes a live attestation of that content.  |

The last column is for a memory. A document has no attestation, so its review records
the review and nothing else.

A review holds no text, so what a correction request finds wrong goes into a
[knowledge report](../knowledge.md#knowledge-reports) on the content that was read,
filed before the review:

```bash
loom call knowledge.reports.submit namespace=<ns> agent=<agent> kind=incorrect \
  target_kind=memory target_key=glossary/sla target_version=<version_text> \
  target_sha256=<content_sha256> problem="The response time is 4 hours, not 8."
loom call stewardship.review namespace=<ns> target_kind=memory target_key=glossary/sla \
  agent=<agent> result=correction_requested if_match_sha256=<content_sha256>
```

`target_version` is the `version_text` and `target_sha256` the `content_sha256` that
`memory.get` returned. A document's report names `target_doc_id`, the `doc_id` that
`knowledge.get` returned, and its `revision` as `target_version`. A memory or a document
written since the read answers 409 and files nothing: read it again, then report and
review what it says. The same words from the same reporter about the same item return
the report already filed, in the `state` it is in now: when that is `resolved` or
`dismissed`, say what is wrong now in other words to file a new one. The review does not
require a report. The dashboard's review dialog makes both calls in this order, so a
review it records as `correction_requested` has its report, and a refused report or a
closed earlier one records no review.

A review needs the writer role on the namespace and a signed-in person: sign in with
`loom login`, or mint the token with `--user-token`. A service account answers 403.
Being named the steward grants nothing, and any person who can write the namespace
reviews; the review names who did. A confirm sets `next_review_at` one interval ahead,
and the item reads `due` inside its last 14 days and `overdue` after. An edit of the
content makes the item read `out_of_date` until its new content is reviewed.
`stewardship.get` returns the item's 20 newest reviews, each with `of_current_content`.

### Verification and review

Verifying a memory and reviewing it are two acts with two records. A document is
reviewed and never verified.

|                          | `memory.verify`                                  | `stewardship.review`                                         |
| ------------------------ | ------------------------------------------------ | ------------------------------------------------------------ |
| Who                      | A writer; a service account attests as `process` | A writer who is a signed-in person                           |
| Records                  | Who attested which content                       | Who reviewed which content, and the result                   |
| Has a date that runs out | No                                               | Yes: `next_review_at`, one interval after a confirm          |
| After an edit            | `verification` reads `stale`                     | `state` reads `out_of_date`                                  |
| Repeated, unchanged      | Writes nothing                                   | Appends a review, so the date moves                          |
| Affects the other        | Records no review; a revoke undoes no review     | A confirm attests; another result removes a live attestation |

The four operations are not MCP tools of the default listings; call them by name through
`loom_op`. How the state is derived, what a review writes and what erasure removes is in
[stewardship](../../architecture/stewardship.md).

## The audit log

Every write that creates or changes memory leaves one hash-only row in `loom.audit_log`
(key, id, content hash, actor, source class, verdict; never the value, and no content
hash of a `high` row). A removal's row names its caller, which no memory row stores
([who removed a memory](#who-removed-a-memory)). Hourly checkpoints chain the log. See
[audit](../observability/audit.md).

## Labels: `governance.declassify`

A row written from reads of other namespaces is labelled with them and hidden from readers
who do not read them ([labels](../../architecture/labels.md)). A read that serves a
labelled row (`memory.get`, `memory.get_by_id`, `memory.list`, `memory.bulk_get`,
`knowledge.get`) answers its `label`: the label namespaces, whether the label holds a
person's entry, and the removals that lapsed whose namespace the reader reads, each with
why; a read that takes `fields` keeps the `label` its answer carries, whether or not they
name it. A holder of a label namespace's declassify role removes it from the labels of
selected rows after a dry run, and reviews the labelled outputs of the namespaces it
answers for ([declassify](../../architecture/labels.md#declassify)). A `filter` whose
`tags` name a people tag of a decision (`decision:owner:<key>`, `decision:maker:<key>`)
selects no memory whose sensitivity is `high`, on the dry run and on the confirm alike;
`items` name one ([who decided, who owns
it](../tasks-and-decisions.md#who-decided-who-owns-it)).

## Where to use it

Where a person or a program reaches each operation of this page that is not served the same
way everywhere: the dashboard, the command line and MCP. HTTP and the five SDKs serve every
operation.

- `governance.declassify`
  ([reference](../../reference/operations/governance.md#governancedeclassify)): in the
  dashboard, Review queue → Labelled outputs → Declassify, which shows the dry run first;
  `loom compliance declassify` with `--dry-run`, then `--confirm` with the preview's hash;
  `loom call governance.declassify`. Not served over MCP: declassifying is a person's
  decision.
- `governance.labelled_list`
  ([reference](../../reference/operations/governance.md#governancelabelled_list)): in the
  dashboard, Review queue → Labelled outputs; `loom call governance.labelled_list`. Not
  served over MCP: the titles it lists go to a person.
- `memory.delete_unreadable`
  ([reference](../../reference/operations/memory.md#memorydelete_unreadable)): the
  `settle:` command `loom worklist --kind label_item_gone` prints under each memory that
  reads for nobody, as an item of its label left Loom, and `--kind kept_person_inactive`
  under each memory kept for a person who left; `loom call memory.delete_unreadable`. Not
  in the dashboard, which cannot open such a memory, and not served over MCP: deleting it
  is a person's decision ([labels](../../architecture/labels.md#when-items-leave)).
- `memory.publish_decline`
  ([reference](../../reference/operations/memory.md#memorypublish_decline)): in the
  dashboard, Review queue → Labelled outputs → Requests, Decline;
  `loom call memory.publish_decline`. Not served over MCP: declining is a person's
  decision.
- `memory.publish_request`
  ([reference](../../reference/operations/memory.md#memorypublish_request)) lets
  you ask someone who can check the sources to publish a memory kept for you.
  In the dashboard, open the memory, choose **Request publication…** and pick
  the destination.
  Loom shows who can publish there before you send the request. You can also
  use `loom call memory.publish_request`. This action requires a person and is
  unavailable over MCP.

  Choose **Check request status** in the open memory to see the result.
  Loom checks the original by ID. After publication, opening that key in
  the destination shows the shared copy. To check the original from the
  command line, pass its `memory_id`, the destination as `target` and
  `dry_run=true` to `memory.publish_request`.

  If the last eligible reviewer loses access, you can still see what
  happened to your request. A preview for that
  destination (`dry_run=true`) returns the earlier request with an empty
  `holders` list. Sending another request needs someone who can publish there.
  If the reviewers change on a request to another namespace, choose
  **Update request** for that namespace. Check the names before sending it again.

## Limits

- **Redaction of a merged-away version is best effort** in `loom.memory`; the mirror is
  scrubbed either way.
- **History is only as complete as the mirror.** A column added to `loom.memory` must be
  added to `loom.memory_versions` and its view in the same migration.
- **A past-time read reconstructs what the mirrors hold.** Memory, shared copies,
  documents, skills, guides and a run's served items are read as recorded. The entity
  graph is read as projected today, and conversations, the code index and tracker
  observations are not reconstructed. Each answer's coverage statement says so
  ([past-time reads](./past-time-reads.md)).
- **`thread_exists=false` is not an error.**
- **A rollback does not restore hard-deleted keys** (`skipped_no_head`), and an agent's
  leaves [protected memories](./conflicts-and-refusal.md#protected-memories) as they are
  (`skipped_protected`). `truncated` says that more keys it can change remain.

## Related

- [Writing memory](./writing.md)
- [Conflicts and refusal](./conflicts-and-refusal.md)
- [Retention and erasure](./retention-and-erasure.md)
- [Audit](../observability/audit.md)
