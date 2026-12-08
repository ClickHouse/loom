# Corrections

A correction is the record of one investigation of doubtful shared knowledge: what a host
was asked to look at, the revision of each input it read, under whose identity and within
which limits. A host, an agent or a client program, opens one with
`knowledge.corrections.open` and reads it with `knowledge.corrections.get`. A host that
stopped opens the same inputs again and gets the same record back.
The host records each stage of its work with `knowledge.corrections.checkpoint` and ends
the correction with a result through `knowledge.corrections.close`.
`knowledge.corrections.list` lists a namespace's corrections with the stopped ones
marked, and `knowledge.corrections.cancel` ends an open one with a reason.

A correction changes no memory and no document. It is the record a later write names as
its reason; the fix itself is an ordinary memory or document write. It is not a
[knowledge report](knowledge-reports.md) either: a report is one person's statement that
something is wrong, and a correction is the work that looks into reports, facts and
documents.

```mermaid
flowchart LR
    H["host"] -->|"knowledge.corrections.open"| C["loom.corrections"]
    H -->|"the same inputs again"| C
    H -->|"knowledge.corrections.checkpoint, close"| C
    C -->|"knowledge.corrections.get, list"| H
    C -->|"knowledge.corrections.get, list"| A["admins of the namespace"]
    H -->|"knowledge.corrections.cancel"| C
    A -->|"knowledge.corrections.cancel"| C
```

## References

Every input is a reference, `<kind>:<identifier>`. Nothing a reference points at is
copied: the record keeps the reference, the revision read and, where the kind has one,
the content hash.

| Reference               | Read under the caller's token as                                                              | Revision kept           | Hash kept                                   |
| ----------------------- | --------------------------------------------------------------------------------------------- | ----------------------- | ------------------------------------------- |
| `report:<report_id>`    | the knowledge report, for its filer or an admin of the namespace                              | the report's `version`  | none                                        |
| `memory:<memory_id>`    | the row `memory.get_by_id` would serve the caller, in this namespace                          | the row's `version`     | the `content_sha256` that op serves         |
| `document:<source URI>` | the namespace's own document at that address                                                  | the document's revision | the `content_sha256` `knowledge.get` serves |
| `gap:<id>`              | a gap of the namespace's latest gap build, for an admin, while `knowledge.gaps.list` shows it | 0                       | none                                        |
| `run:<id>`              | one of the namespace's runs                                                                   | 0                       | none                                        |
| `reflection:<id>`       | the reflection memory at that key under the correction's identity tuple                       | the row's `version`     | its `content_sha256`                        |

An identifier is at most 512 characters; a memory's is its id, a report's at most 64
characters, and a document's is its address whole, colons included. A per-reader copy of
a connected source is not a reference and reads as absent.

## Opening and resuming

`knowledge.corrections.open` takes 1 to 10 inputs, none twice, the identity tuple the
correction is stored under (`agent`, `user_id`, `session_id`), `limits` and an optional
`run_id`. The caller needs the writer role on the namespace and must be able to read every
input now. An input that is absent and one the caller may not read refuse the open with
the same 422: `reason: "input_not_found"` and the input's `index`.

The id is `cor-`, 20 hexadecimal characters, a dash and the attempt in two digits. The 20
characters are a hash of the org, the namespace, the opener and the sorted inputs, so the
same opener naming the same inputs in any order reaches the same corrections. A repeat of
the open returns the newest attempt as it is stored, with `resumed: true`, while that
attempt is `open` or its plan still waits for review or is applied in part. It keeps the
revisions read at the first open and ignores the repeat's `limits` and `run_id`. A retry of an open whose
answer was lost is such a repeat. Once the newest attempt is finished, the next open
creates the next attempt, up to 20; a twenty-first is refused with 409
`PRECONDITION_FAILED` and `reason: "attempts_exhausted"`.

The opener is the token's principal. A server without sign-in has no token that names a
caller, so it opens no correction: the open answers 422 with `reason: "signed_out"`.

## Who reads a correction

The opener and the namespace's admins read a correction. Anyone else gets
`{"found": false}`, the answer for an id that does not exist. The opener reads each
input and each reference a stage inspected as it was stored. For any other reader each
reference is read again under that reader's token, and one the reader cannot read now is
served with its `kind`, and a stage's with its `state`, alone: `ref` empty, `revision` 0
and `sha256` empty. A stage's `outputs` are served as the host gave them to every reader
of the correction: Loom reads none of them, so one says nothing about whether a record
exists. A token narrowed to one user's rows reaches no op of the family.

`revision_text` carries `revision` as a decimal string: a memory version is above 2^53,
which a JavaScript number rounds.

## Stages

`knowledge.corrections.checkpoint` stores one stage of an open correction. Only the
opener calls it: a caller who may not read the correction gets 404
`RESOURCE_NOT_FOUND`, the answer for an id that does not exist, and an admin of the
namespace who did not open it gets 403 `AUTH_INSUFFICIENT`. The call is not audited: the
stage is its own record.

| Field       | Holds                                                                                                             |
| ----------- | ----------------------------------------------------------------------------------------------------------------- |
| `stage`     | a name unique in the correction: 1 to 64 letters, digits, `.`, `_`, `:` and `-`                                   |
| `outcome`   | `completed`, `skipped` or `failed`                                                                                |
| `reason`    | at most 500 characters once trimmed, required for `skipped` and `failed`, screened as a cancel's reason is        |
| `inspected` | references the stage read, none twice, each read under the caller's token                                         |
| `external`  | sources the host read under its own credentials: `label`, `address` and `state`                                   |
| `outputs`   | at most 10 references to what the stage produced, stored as given and never read                                  |
| `cost`      | `usd` (0 to 1000), `input_tokens`, `output_tokens` and `model` (at most 128 characters); each defaults to 0 or '' |

A body that breaks a bound is refused with 422 `VALIDATION_FAILED` and nothing is stored.

An inspected reference has the form of an input. A document may also name the revision
the host read, `document:<source URI>@<revision>`: when the text after `document:` ends
in `@` and 1 to 20 digits, those digits are the revision and the rest is the address. An
address that itself ends that way is written with its revision.

Each inspected reference is stored as `ref`, `kind`, `revision`, `sha256` and a `state`:

| `state`      | Means                                                                                                 | Revision and hash kept            |
| ------------ | ----------------------------------------------------------------------------------------------------- | --------------------------------- |
| `read`       | the caller read the record                                                                            | those the open keeps for the kind |
| `missing`    | no run or document is there                                                                           | none                              |
| `unreadable` | nothing was read for the caller: the record is absent or not the caller's to read, or its read failed | none                              |

`missing` and `unreadable` are the explicit gaps of the correction. `missing` is said
only for a run and a document, which every reader of the namespace reads, so it tells
the caller nothing they could not read; a per-reader copy of a connected source reads as
`missing` too. A report, a memory row, a reflection and a gap have readers of their own,
and telling an absent one from one the caller may not read would confirm that the record
exists, so both are `unreadable`. A read that fails is `unreadable`, never `read`.

A document named at a revision keeps that revision. Loom reads a document at its head
only: the hash is the head's when the head is that revision and empty when the head has
moved on, and a revision above the head's is `missing`.

An external source is a `label` (1 to 200 characters, screened), an optional `address`
(at most 500 characters) and a `state`: `read`, `unavailable` or `no_access`. The address
is kept as scheme, host, port and path: userinfo, query and fragment are dropped before
anything is stored, and an address with no scheme and host is refused with 422 and
`reason: "address_form"`. Loom reads no external source and does not check that its
address answers: each is served with `verified: false`.

Under the correction's claim the stored row is judged in this order:

| The correction                                                                   | The call                                                             |
| -------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| holds a stage of that name with the same content                                 | answers the stored correction and writes nothing, whatever its state |
| holds a stage of that name with other content                                    | is refused with 409 `PRECONDITION_FAILED`, `reason: "stage_differs"` |
| is not `open`                                                                    | is refused with 409, `reason: "state"` and `state`                   |
| holds `limits.max_stages` stages                                                 | is refused with 422, `reason: "stages_exhausted"`                    |
| would cite more than `limits.max_refs` inspected references and external sources | is refused with 422, `reason: "refs_exhausted"`                      |

The content compared is the outcome, the reason, the inspected references as sent, the
external sources with their stored addresses, the outputs and the cost as sent. A retry
of a checkpoint whose answer was lost is therefore answered without a second write, and
its cost is counted once. Two checkpoints of different stages sent at the same moment
both land: the second waits for the claim and is appended to the row the first wrote.

The answer is the correction. `knowledge.corrections.get` serves `stages` in the order
they were stored, each with `stage`, `outcome`, `reason`, `inspected`, `external`,
`outputs`, `cost` and `at`, the time it was stored.

### Cost and the spend limit

The server adds `source` to a stage's `cost`: `reported` for every stage the op stores,
because Loom did not measure it, and `metered` for a stage a server job stores after
making the model call itself. No request field sets it. `cost_usd` is the sum of the
stages' `cost.usd`.

When `cost_usd` is above `limits.max_usd`, the version that stores the stage also closes
the correction: `state` `closed`, `result` `budget_exhausted` and the reason "Reported
spend is above the limit of this correction; open the next attempt with a limit." Spend
up to the limit itself keeps the correction open: a sum that differs from the limit only
by the rounding of binary fractions, as three stages of 0.1 against 0.3 do, is at the
limit. The limit defaults to 0, so a correction opened without `max_usd` closes at the
first stage that reports spend: model-backed work is opt-in by setting the bound.
Recording a correction calls no model, and Loom adds none to any write or read.

### `changed_since`

Every input and every inspected reference is served with `changed_since`: whether the
record has another revision now than the one kept, read under the reader's token.

| `changed_since` | Means                                                                                                                                 |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| `false`         | the record is at the revision kept                                                                                                    |
| `true`          | the record was written again, or it is a run or a document that is gone                                                               |
| `null`          | the reference was stored `missing` or `unreadable`, or it is a report, a memory row, a reflection or a gap the reader cannot read now |

A revision moves on every write of a record, including one that leaves its text as it
was, such as a rechunk of a document or a pin of a fact. `true` therefore says that the
record was written again; compare the content to learn whether it differs.

A memory row's revision is read from ClickHouse under either storage authority. Under
the Postgres memory authority ClickHouse holds a version only after the publish delay,
so for that moment `changed_since` reads `false` after a write, `true` for a row a stage
read at a version ClickHouse does not hold yet, and `null` for a row it does not hold at
all. It is a hint to look, never a gate.

A read issues one statement for the correction, one for all its reports, one for all its
memory rows and one for all its documents, and one read for each run, gap and reflection,
with at most 8 reads open at a time.

## Results

`knowledge.corrections.close` ends an open correction with a `result` and a `reason` of
1 to 500 characters, screened as a cancel's is. Only the opener calls it, with the
answers a checkpoint gives anyone else. The call is not audited.

| `result`               | Means                                  |
| ---------------------- | -------------------------------------- |
| `no_correction_needed` | the investigation found nothing to fix |
| `evidence_unavailable` | the evidence needed could not be read  |
| `budget_exhausted`     | the work or the spend allowed ran out  |

| The correction is               | The call                                                                           |
| ------------------------------- | ---------------------------------------------------------------------------------- |
| `open`                          | writes the next version: `state` `closed`, the result and the reason               |
| `closed` with the same `result` | answers the stored correction and writes nothing, whatever its reason              |
| `closed` with another `result`  | is refused with 409 `PRECONDITION_FAILED`, `reason: "state"`, `state` and `result` |
| `cancelled`                     | is refused with 409, `reason: "state"` and `state`                                 |

A result is final: a closed correction takes no stage, no second result and no cancel,
and the next open of the same inputs is a new attempt.

## Listing

`knowledge.corrections.list` answers one page of the namespace's corrections, newest
change first. An admin of the namespace lists every correction of the namespace; any
other caller lists the ones they opened. The caller needs the writer role.

| Filter        | Keeps                                                               |
| ------------- | ------------------------------------------------------------------- |
| `states`      | corrections in one of the states `open`, `closed`, `cancelled`      |
| `plan_states` | corrections whose change plan is in one of the states listed        |
| `interrupted` | `true`: the interrupted ones; `false`: the others; omitted: both    |
| `report_id`   | corrections opened on that [knowledge report](knowledge-reports.md) |

The plan states are `awaiting_review`, `partly_applied`, `applied`, `rejected` and
`stale`. Every filter is part of the one statement that reads the page, so a page holds
`limit` rows while more match. `limit` is 1 to 100 and defaults to 50.

Each row carries `correction_id`, `version`, `state`, `result`, `plan_state`,
`plan_items`, `applied_items`, `opened_by`, `report_ids`, `attempt`, `cost_usd`,
`interrupted`, `opened_at` and `updated_at`. `plan_state` is empty and the two counts are
0 while the correction has no plan. A row carries no input: read the correction for them.

`next_cursor` is empty on the last page. Otherwise pass it back as `cursor` for the next
page. A cursor reads back only for the org and the namespace it was issued for; any other
value is refused with 422 `VALIDATION_FAILED`. An empty namespace and a filter nothing
matches answer no items and an empty `next_cursor`.

## States and `interrupted`

A correction is `open`, `closed` or `cancelled`. `interrupted` is true when it is `open`
and has had no write for longer than its `max_idle_s`: its host stopped. Nothing is
stored and no worker marks rows. `knowledge.corrections.get` computes it from the
server's clock, and the listing computes it in its statement from the store's clock, so a
correction within the two clocks' skew of its bound can read differently on the two for
that long. Opening the same inputs again resumes it.

`actions` lists the review calls the caller may make on the correction now, each named
by its op's last word, and `action_reasons` gives one reason code for each review call
that is not offered. `cancel` is offered while the correction is `open`; on a closed or
cancelled one `action_reasons.cancel` is `state`. The host's own steps are never listed.

## Cancelling

`knowledge.corrections.cancel` ends an open correction. Its opener and the admins of the
namespace may call it. Anyone else gets 404 `RESOURCE_NOT_FOUND`, the answer for an id
that does not exist, before any claim is taken.

`reason` is required: 1 to 500 characters once trimmed. Text that reads as a credential,
a card or identity number or a stated PIN is refused with 422 `VALIDATION_FAILED`,
`reason: "sensitive_text"` and `field: "reason"`, and nothing is stored.

| The correction is | The call                                                                  |
| ----------------- | ------------------------------------------------------------------------- |
| `open`            | writes the next version: `state` `cancelled`, the reason and `decided_by` |
| `cancelled`       | answers the stored correction and writes nothing, whatever its reason     |
| `closed`          | is refused with 409 `PRECONDITION_FAILED`, `reason: "state"` and `state`  |

`decided_by` is the person behind the cancelling token, folded onto one spelling, also
when the opener cancels. A token no person stands behind (an agent's own account) stores
its own subject, and a call with no token stores `-`. The answer is the
correction as `knowledge.corrections.get` serves it to the caller. The call is audited.

A cancelled correction is not resumed: the next open of the same inputs by the same
opener creates the next attempt.

## Bounds

| Bound                     | Value                             |
| ------------------------- | --------------------------------- |
| Inputs of one correction  | 1 to 10                           |
| Attempts of one input set | 20 for one opener                 |
| `limits.max_stages`       | 1 to 20, default 20               |
| `limits.max_refs`         | 1 to 50, default 50               |
| `limits.max_usd`          | 0 to 1000, default 0              |
| `limits.max_idle_s`       | 60 to 86400 seconds, default 3600 |
| Outputs of one stage      | 10                                |
| A stage's name            | 64 characters                     |
| A reason                  | 500 characters                    |
| An external label         | 200 characters                    |
| An external address       | 500 characters                    |
| `cost.usd` of one stage   | 0 to 1000                         |

`limits.max_refs` bounds the inspected references and the external sources of all stages
together, so the row stays bounded.

## Storage

`loom.corrections` is a `ReplacingMergeTree(version)` sorted by
`(org, namespace, correction_id)`. A correction is one row: the open writes version 1
and each change writes the next version of the whole row, so a read takes the latest
with `FINAL`. A get is a point read on the full sort key; the open reads the newest
attempt of its id base, a key range that holds at most 20 rows. A listing is one
statement over the namespace's key range that reads no JSON column (`inputs`, `limits`,
`stages`, `plan`, `outcomes`), ordered by `(updated_at, correction_id)` and cut at one
row more than the page, whose presence says another page follows. The table has no
partition and no TTL: a correction is the record of why a later revision exists. The
table is in ClickHouse under either storage authority; a correction is not live memory.

Each version carries the identity tuple, `opened_by`, and the `actor` and `source_class`
the server stamped on the write. `people` holds the persons the row rests on: the person
behind the opener's token and the filer of each report among the inputs, each folded onto
one spelling, and, as stored, the user of each memory row or reflection among the inputs
that is stored for one user and the row's own `user_id`. The version that stores a
stage adds the same persons for the records the stage read. A user erasure compares each
of them in lower case with every spelling of the user.

`stages` is a JSON list. A stage holds references with their revisions and hashes, the
external labels and addresses and the opener's reason: no document text and no memory
value.

### Writes

One writer at a time opens an opener's input set: the open holds a claim on the id base
for the read of the newest attempt and the insert. A checkpoint, a close and a cancel hold the
same claim for their read of the correction and their insert, so two cancels at once
write one version and two stages at once are both kept. A claim that stays held answers
503 `OVERLOADED` with `retry_after_s: 1`.

Every correction write of one organisation runs inside one write fence,
`corrections.writer/<org>`, which both correction erasure steps also take. The writes of
an organisation therefore run one at a time. A fence that stays contended answers 503
`BACKEND_UNAVAILABLE`; resend the same call, which is safe for every op of the family.

## Erasure

Inside the fence, before the insert, every write of a correction checks the erasure
ledger for the namespace and every person the row names, the canceller among them. An erasure that
reaches the row and is unfinished, or finished after the request began, refuses the call
with 409 `ERASURE_RUNNING`, and nothing is stored. A ledger that cannot be read counts as
an erasure.

- A namespace erasure deletes every version of the namespace's corrections
  (`corrections.delete`).
- A user erasure deletes every version of a correction that rests on the user in any
  version: one of the user's spellings in `people` or as `user_id`. A correction that
  came to rest on the user through a stage is deleted whole. On a correction the user
  only decided, it clears `decided_by`, `decision_reason` and that version's `actor`, and
  the `reason` of a cancelled correction, which is the canceller's words. A closed
  correction's `reason` is its opener's and stays.

Both steps run inside the write fence, after any write in flight, and the residue census
counts the table in both scopes.

## Rolling upgrades

A build one release behind has no op, no reader and no erasure step for the table. While
any live replica of any deployment sharing the database has a schema version below the
table's migration, or no heartbeat has been read, `knowledge.corrections.open`,
`knowledge.corrections.checkpoint`, `knowledge.corrections.close` and
`knowledge.corrections.cancel` answer 503 `OVERLOADED` with `retry_after_s: 30`. Before a
rollback, delete the table's rows, and
delete again after the first older replica serves, or accept no erasure request until
this build serves again: an erasure the older build completes leaves the table
([rolling upgrades](rolling-upgrades.md#the-rules)).

## Without the dashboard

No dashboard page shows corrections. The generated SDKs carry the six ops
(`agent.client.knowledge.corrections_open(...)`, `.corrections_checkpoint(...)`,
`.corrections_close(...)`, `.corrections_get(...)`, `.corrections_list(...)` and
`.corrections_cancel(...)` in Python). `loom corrections` lists, reads and cancels, and
`loom call` sends a host's own steps, each with a JSON body:

```console
$ loom call knowledge.corrections.open --namespace <ns> --data @open.json
$ loom call knowledge.corrections.checkpoint --namespace <ns> --data @stage.json
$ loom call knowledge.corrections.close --namespace <ns> --data @close.json
$ loom corrections list --namespace <ns> --state open --interrupted
$ loom corrections show <correction_id> --namespace <ns>
$ loom corrections cancel <correction_id> --namespace <ns> --reason "The host stopped." --apply
```

`list` prints one line per correction: its id, its state (`open, interrupted` for a
stopped one), its result, the plan state with the applied and planned counts, its opener
and the age of its last write, then the `--cursor` of the next page when there is one.
`--state` and `--plan-state` repeat, and `--report <id>` keeps the corrections opened on
one report. `show` prints the correction with each input's kind, reference and revision
(an input the caller cannot read prints as its kind and "not readable by you"), one line
a stage, who cancelled it, and each review call with the reason for one that is not
offered. A stage's line holds its position and name, its outcome, how many references it
read and how many are gaps, how many external sources it names, its cost with who
measured it (`$0.42 reported`) and its reason. `cancel`
is a dry run that sends nothing unless it is given `--apply`. Each command takes `--json`
for the operation's answer and exits 1 when the server refuses the call or no correction
the caller can read has the id.
