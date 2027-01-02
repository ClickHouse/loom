# Copy rules

A copy rule is a namespace's saved criteria for copying memories into it from another namespace of the same org. It names the source namespace, typed conditions, the person who owns it and whether it is enabled. This page describes what a rule stores, who may save, list, delete, preview and run one, the schedule its owner consents to and the worker that runs it, how a rule is evaluated, what a run writes, who reads a run's record, the record of a rule's last run, a statement that counts the copies a person removed, the tables, erasure and the rolling-upgrade gates.

A stored rule copies nothing: it is configuration. One operation evaluates a rule, `memory.copy_rule.run`. By default it answers what the rule would propose without writing a memory. With `dry_run: false` the rule's owner runs it, or a service account runs it once its owner consented to a schedule, and each new match becomes a proposal in the destination that another administrator decides. A worker makes that same run of each scheduled rule when it is due.

## Where a rule lives

A rule belongs to the namespace it writes into, the destination. The destination's role checks govern it: the transport authorizes `(org, namespace)` for each operation, a viewer of the destination reads what feeds it, and its administrators delete a rule they do not want.

The source is named by `from_namespace` and is in the same org: the operations take one `org` field. A rule keeps its source for its whole life. A save that names another source is refused with 409 `PRECONDITION_FAILED`, and the owner deletes the rule and saves another.

Neither end is a collection, a personal collection, or the namespace of a document mirror or a code store, and a rule never reads the namespace it writes into. Each of those is a 422 `VALIDATION_FAILED`.

## Conditions

Every condition a rule states must hold for a memory to be selected.

| Condition             | Selects                                                                                                                                                                     |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory_type`         | Memories of that type. `profile` and `definition` are refused.                                                                                                              |
| `key_prefix`          | Memories whose key starts with the prefix, at most 256 characters.                                                                                                          |
| `tags_all`            | Memories carrying every tag listed, at most 50.                                                                                                                             |
| `tags_any`            | Memories carrying at least one tag listed, at most 50.                                                                                                                      |
| `pinned`              | Pinned memories. Only `true` is accepted.                                                                                                                                   |
| `verified`            | Verified memories. Only `true` is accepted.                                                                                                                                 |
| `updated_within_days` | Memories updated within that many days, 1 to 3650. It narrows a rule and does not make one by itself.                                                                       |
| `agent`               | Memories one agent label of the source wrote. It narrows a rule and does not make one by itself.                                                                            |
| `served_to`           | Memories whose current content was served to at least `readers` readers other than the writer within `within_days` days. It narrows a rule and does not make one by itself. |

A rule states at least one of the first six, so it never selects a whole namespace, everything one agent wrote or everything that was read.

`served_to` is an object with two required numbers, `readers` (1 to 20) and `within_days` (1 to 90), and no other key. It reads the source namespace's [read receipts](read-receipts.md) of kind `memory`:

- A reader is the user a read ran as, else the token's subject, in lower case. One reader who read ten times is one reader, and every receipt counts, whichever client made the read.
- The memory's writer is left out. The writer is the subject of the memory's `actor`, compared in lower case and without its kind (`human:alice` wrote, `alice` read). A memory a pipeline wrote has no writer to leave out.
- Only receipts of the memory's current content count: a receipt carries the content hash that was served, so a read of an earlier content of the key does not count, and neither does a receipt that recorded no hash.
- The window ends at the evaluation and is measured to the second. Receipts are kept at least 90 days (`retention_read_receipts_days` accepts no less), so no window outlives the receipts it counts.

Being served is a signal of use. It accepts nothing and verifies nothing: a run still only proposes. A user erasure that removes a reader's receipts lowers the count, so a memory may stop matching; a copy already accepted is then listed among the copies whose source stopped matching. `memory_type`, `key_prefix`, `tags_all` and `tags_any` have the meaning of the same fields of a `memory.apply` filter. As there, conditions that name a people tag (`decision:owner:<key>`, `decision:maker:<key>`) select no memory whose sensitivity is `high`: a people tag names a decision's owner or decision maker, and a rule copies no `high` value.

An unknown condition is refused. The conditions are stored as JSON with only the stated fields, the tags sorted and without repeats, and the keys in order, so two bodies that select the same memories store the same text.

A rule whose stored conditions this build cannot parse, such as one that a later build saved with a condition this build does not know, is listed with `readable: false` and its conditions as stored. This build treats it as selecting nothing: reading the conditions it does know would select more than the owner saved.

## Operations

| Operation                 | Role   | Does                                                                                                                                                                                                                                                                                        |
| ------------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.copy_rule.set`    | writer | Stores a rule, or replaces the caller's own. The whole rule is sent: `enabled` left out is false. `schedule_hours` left out keeps the rule's [schedule](#schedule).                                                                                                                         |
| `memory.copy_rule.list`   | viewer | Lists the namespace's rules by `rule_id`, or the one named, each with its last run and when it is next due ([run record](#run-record)), and whether the deployment makes unattended runs ([the switch](#the-switch)). An unknown id answers an empty list.                                  |
| `memory.copy_rule.delete` | writer | Deletes a rule. No memory is deleted.                                                                                                                                                                                                                                                       |
| `memory.copy_rule.run`    | writer | Previews what a rule would propose, memory by memory (see [evaluation](#evaluation)), and writes no memory. With `dry_run: false`, [runs](#run) the rule for its owner, or for a service account when its schedule is live and due ([runs with nobody present](#runs-with-nobody-present)). |

All four are experimental. Over MCP, `memory.copy_rule.list` and `memory.copy_rule.run` are called by name through `loom_op`; `set` and `delete` answer `OP_NOT_ON_MCP`, because a person saves and deletes a rule. The dashboard's Copy rules tab calls all four: a writer previews a rule there and its owner runs the previewed revision ([Copy rules](../features/dashboard.md#copy-rules)). A token whose read scope is narrowed below the namespace is refused all four. [Every action on every surface](../features/namespaces-and-sharing.md#every-action-on-every-surface) lists what MCP, the SDKs, the CLI and the dashboard offer for each action.

### Who may save

`memory.copy_rule.set` checks, in this order:

1. The body: `rule_id` is 1 to 64 characters of lowercase letters, digits, `_` and `-`, starting with a letter or a digit; the conditions and the two namespace names pass the rules above. Otherwise 422 `VALIDATION_FAILED`.
2. The caller is a signed-in person: a token with a subject that is not a service account. Otherwise 403 `AUTH_INSUFFICIENT`. On a deployment with sign-in off, a call that sends no token has no person, so it stores no rule, except on a single-user server only its own machine reaches, where the one user saves and runs rules as `you` and, with no second person, accepts their copies ([the one user](security.md#the-one-user)).
3. Every live replica runs a build that knows the table (see [rolling upgrades](#rolling-upgrades)). Otherwise 503 `OVERLOADED` with a 30-second retry.
4. The caller can read the source namespace. Otherwise 403 `AUTH_INSUFFICIENT`, with the same answer whether the source exists or not.

The rest runs under one deployment-wide claim for the destination namespace, which `delete` takes too, so two saves of one id are ordered and the second reads the first's row. A claim that is not free within five seconds answers 503 `OVERLOADED`.

| Stored row for the id       | Answer                                                                                                                                                                                                                                                        |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| None                        | Stored with revision 1 and no schedule, owned by the caller. A namespace that already holds 100 live rules answers 409 `PRECONDITION_FAILED`.                                                                                                                 |
| Live, owned by someone else | 403 `AUTH_INSUFFICIENT`.                                                                                                                                                                                                                                      |
| Live, owned by the caller   | The revision rises by one when the conditions differ, which ends the schedule, and stays when only `enabled` or the schedule changes. A body that leaves the conditions, `enabled` and the schedule as stored writes nothing. Another source is refused, 409. |
| Deleted                     | Stored anew above the deleted rule's revision, with no schedule, owned by the caller.                                                                                                                                                                         |

A save that stores a consent to a [schedule](#schedule) makes one more check under the claim, before the row is written: [the owner's standing](#the-owners-standing). The check of step 4 reads the caller's token; this one reads the owner's grants alone.

A revision number names one set of conditions for the life of the id. The answer is the stored rule and `revised`, which is true when the call stored a new revision.

The owner is the token's subject, never a field of the body.

### Who may list

Every viewer of the destination reads each rule's conditions, owner and [schedule](#schedule). The source's name is told only to a caller who reads the source, by the check a read of the source takes, made once for each distinct source in the list, and a restricted source then leaves the restricted-access audit row. Any other caller, and one whose check could not be made, gets `from_namespace: ""` and the rest of the rule: a blank name does not say why, so it does not tell that a source is restricted. Each rule also carries `executed_as`, the `source_trace` every proposal of the rule at its revision carries: `copy_rule:<rule_id>@<revision>`. Each rule carries `last_run` and `next_due` too; the reason of a last run is read by fewer callers ([run record](#run-record)).

### Who may delete

The rule's owner, or an administrator of the destination. An administrator may be a service account: stopping what feeds a namespace needs no person. Another caller is refused with 403 `AUTH_INSUFFICIENT`, an id the namespace never held answers 404 `RESOURCE_NOT_FOUND`, and a rule already deleted answers `deleted: false`.

## Schedule

A schedule is the owner's stored consent that a rule may run unattended every so many hours, at one revision. Storing a schedule runs nothing: it records the interval, the revision the owner previewed and when the consent was given, and each rule lists it. [The worker](#the-worker) runs a rule whose schedule is live when it is due.

The consent is a save. `memory.copy_rule.set` takes two fields for it:

| Field               | Meaning                                                                                                                                               |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `schedule_hours`    | 1 to 720: the rule may run unattended every that many hours. 0 turns the schedule off. Left out, the save keeps the stored schedule.                  |
| `schedule_revision` | The rule's revision the owner previewed and consents to. Required with `schedule_hours` of 1 to 720, and refused without it: 422 `VALIDATION_FAILED`. |

A consent is stored only for a revision that existed before the call:

- A save that stores a new revision carries no consent. The first save of a rule, a save over a deleted id and a save that changes the conditions are refused with 409 `PRECONDITION_FAILED` when they name `schedule_hours` of 1 to 720, and store nothing, the conditions included, so the revision the refusal names is not stored. The owner saves the rule without a schedule, previews the revision that save stored, then consents to it.
- A `schedule_revision` that is not the rule's revision is refused with 409 `PRECONDITION_FAILED`, naming the revision to preview.

So the person who consents is the rule's owner, since only the owner saves a live rule, and the consent names conditions the owner could preview.

What a save leaves of a stored schedule:

| The save                                             | The schedule after it                                            |
| ---------------------------------------------------- | ---------------------------------------------------------------- |
| Leaves `schedule_hours` out and keeps the conditions | Kept with its consent time. A pause and a resume are such saves. |
| Changes the conditions                               | None: the consent named the revision before it.                  |
| Sends `schedule_hours: 0`                            | None.                                                            |
| Sends the stored interval and revision again         | Kept with its consent time; nothing is written.                  |
| Sends another interval for the rule's revision       | The new interval, consented at the time of the save.             |

A delete clears the schedule, and a rule saved again over the deleted id starts with none.

A rule lists its schedule as `schedule`: `every_hours`, `revision`, `consented_at` and `live`, or `null` when it has none. A schedule is live while the rule is enabled, not deleted and at the revision the schedule names, and the row holds the consent's time. A paused rule keeps its schedule and lists it with `live: false`; the schedule is live again once the rule is enabled. A consent may be stored on a paused rule.

`loom copy-rule schedule <rule_id> --namespace <ns> --every <n>h|<n>d --revision <n>` stores a consent from a terminal, and `--off` in place of `--every` and `--revision` turns the schedule off. The command reads the rule and saves it back as stored with the schedule. The save replaces the rule: a pause or a resume made between the read and the save is overwritten, and `--off` also overwrites a change of the conditions or a delete made in that window, while a consent sent after either is refused. `loom copy-rule list --namespace <ns>` prints each rule with its schedule, its last run and when it is next due.

### The owner's standing

A consent outlives the request that gave it, and a run with nobody present has no token. What a schedule relies on is what is left of its owner's authority: the owner's grants, the revocation list and the directory. `standing` (`server/memory/app/copy_rule_standing.py`) decides from those alone whether the rule may run with nobody present. It reads no token and no request state, and its answer is not stored: it is read each time it is asked.

It answers the first of these that holds:

| Order | What is read                                                                                                                                                                                                                                                                      | Answer              |
| ----- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------- |
| 1     | Whether the deployment requires sign-in. Where it does not, nothing vouches for a person.                                                                                                                                                                                         | `unverified`        |
| 2     | The directory's classification of the source, then of the destination, then of each namespace the default label of either names. A restricted namespace opens only to a token that names it, and a run with nobody present has none, so this is decided before any grant is read. | `restricted`        |
| 3     | The revocation list, for every verified spelling of the owner: an outright revocation, or a cutoff after the consent. Then the owner's provisioning state: a deactivated owner.                                                                                                   | `owner_revoked`     |
| 4     | The owner's grants, read past every cache: viewer on the source, writer on the destination, and viewer on each namespace the default label of either names.                                                                                                                       | `owner_lost_access` |
| 5     | Nothing more.                                                                                                                                                                                                                                                                     | `ok`                |

Step 4 is the caller's own check a request takes, made by `authz.claims_reach` on claims built for the owner: the owner's subject and org, no namespace and no role, issued at the consent. The gate's label step admits a caller to a namespace with a default label, at any role, only when it reads every namespace the label names, so step 4 asks the same of the source's and the destination's default labels, read from the org's cached label settings, and applies no default label of those namespaces in turn ([labels](labels.md#reading-a-labelled-namespace)): an owner who, signed in, could not read the source or write the destination does neither in a run. Nothing a token carries admits such claims: a grant does, under any spelling of the owner that the directory verifies, and so does the rule that opens an org-readable repository to the members of its org, as for any request. A read that fails in steps 2 to 4 answers `unverified`, never a refusal that names a cause: an outage is a retry. Step 3 reads the revocation list under the spellings the directory returns for the owner, and that read takes at most eight accounts that name a subject: one that returns eight may have left a spelling out, so it answers `unverified` too (`aliases.whole_ties`). No retry changes that answer: it stands until fewer than eight accounts name the owner.

A save asks for the owner's standing when it stores a new consent time, whatever `enabled` says: a `schedule_hours` of 1 to 720 whose interval or revision differs from the stored schedule. The consent time is the time of the save, to the second, so a revocation cutoff before it does not refuse an owner who signed in again since. Any answer but `ok` stores nothing, the rest of the body included, and the refusal carries the answer as `reason` in its detail:

| `reason`            | Refusal                                                                                                                                                                                                                                                                                          |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `restricted`        | 422 `VALIDATION_FAILED`: a scheduled run never reads a restricted namespace.                                                                                                                                                                                                                     |
| `owner_lost_access` | 403 `AUTH_INSUFFICIENT`, naming the viewer grant on the source and the writer grant on the destination that the owner needs.                                                                                                                                                                     |
| `owner_revoked`     | 403 `AUTH_INSUFFICIENT`: the owner's sign-in is revoked or deactivated.                                                                                                                                                                                                                          |
| `unverified`        | 503 `BACKEND_UNAVAILABLE` with a retry time: the owner's access could not be checked. The retry time is sent at the tie bound too, where no retry changes the answer. On a deployment with sign-in off, 409 `PRECONDITION_FAILED` with the same `reason` and no retry time: no retry changes it. |

An owner whose access to either namespace comes from a token's claims or from a role is told so at the consent: `owner_lost_access`. A save that stores no new consent makes no check: a pause, a resume, `schedule_hours: 0` and the same consent sent again. So an owner whose access comes from a token can still pause, turn off and delete the rule.

## Evaluation

`memory.copy_rule.run` evaluates a rule and answers what a run would propose, memory by memory. A preview, the default (`dry_run: true`), writes no memory, refusal or event: the one row it leaves is its audit row. A paused rule previews as an enabled one. A [run](#run) (`dry_run: false`) makes the same evaluation and then writes.

The call checks, in this order:

1. The rule exists and is not deleted. Otherwise 404 `RESOURCE_NOT_FOUND`.
2. This build can parse the stored conditions. Otherwise 422 `VALIDATION_FAILED`, and no memory is read.
3. The caller can read the source namespace. This is checked on every call: the grant that let the owner save the rule may be gone, and the caller need not be the owner. Otherwise 403 `AUTH_INSUFFICIENT`, saying that the caller cannot read the rule's source without naming it, and no count. A call admitted to a restricted source leaves the restricted-access audit row.
4. Read receipts are on (`read_receipts_enabled`), for a rule that holds `served_to`. Otherwise 422 `VALIDATION_FAILED` with `reason: usage_unavailable`, and no memory is read: with no receipt recorded the rule would read as one nothing matches.

Then it reads memory three times: the candidates, the destination's rows at their keys, and the copies the rule's runs wrote. Under the Postgres memory authority the reads start once ClickHouse holds every write committed in the two namespaces and in the destination's derived shadow, where a labelled copy is stored, or the call answers 503. A read that fails fails the call: no answer is built from a part of them.

### Candidates

The source query checks the team and rule of a project lesson before it counts candidates. A lesson for another team takes no slot, even when the topic matches. The copy checks the route again on the current source row.

One statement reads the source: the live memories of `from_namespace` that meet every condition, are filed under no user and lie inside the run's read scope and label scope, ordered by key, agent and session. A preview and the owner's run read in the caller's. A [run with nobody present](#runs-with-nobody-present) reads the whole namespace in its owner's label scope (`copy_rule_standing.owner_scope`): a memory whose removal lapsed is a candidate only where the gate admits the owner to the removed namespace now, and while the org's removals are past their bound no memory that carries one is, so the run copies no memory its owner does not read. A run whose owner's label scope cannot be checked, because the removals went unread or a gate check could not be verified, reads no memory and is recorded `failed`, `standing_unverified`: it would read fewer memories and be recorded as a run that ended. A requested run also reads in its requester's label scope, so its answer names no memory the requester does not read; one whose requester's label scope of the source is `removals_unverified` (removals unread or a gate check unverified) is recorded `failed`, `standing_unverified`, too. A memory a label scope leaves out is no candidate, as for a missing memory, so no answer names it. A memory of the source's derived shadow is never one, since a rule never copies it ([labels](labels.md#columns)). The audit row of every call counts the candidates, every row the statement returned and every head that replaced one included, in its counts and `truncated`, and a reader of the source a removal leaves out does not read the memories that carry it, so the row's counts are answered only to a reader of the source who holds every removal entry of it ([who reads a run's record](#who-reads-a-runs-record)). At most 1,000 are evaluated. When more match, the answer says `truncated: true` and covers the first 1,000. Under the Postgres memory authority each row read is replaced by the authority's head, and a head that no longer meets the conditions, or that the run's label scope leaves out, is dropped.

A memory filed under a user (`user_id` other than `-`) is never a candidate: its copy would be filed under no user, outside that user's erasure.

Each condition has one definition, evaluated in ClickHouse for the read and in Python for a head the authority returns:

| Condition             | A memory meets it when                                                                                                                            |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory_type`         | Its type equals the value.                                                                                                                        |
| `key_prefix`          | Its key starts with the value.                                                                                                                    |
| `tags_all`            | It carries every tag listed.                                                                                                                      |
| `tags_any`            | It carries at least one tag listed.                                                                                                               |
| `pinned`              | It is pinned.                                                                                                                                     |
| `verified`            | Its attestation binds its current content hash, the attesting actor is a person (`human:`), and that actor is not the actor who wrote the memory. |
| `updated_within_days` | Its `updated_at` is at most that many days before the call.                                                                                       |
| `agent`               | Its agent label equals the value.                                                                                                                 |

`served_to` is not in that table: it is judged from receipts, never from the memory's own columns, in two reads of `loom.read_receipts` that only a rule holding the condition makes.

1. The candidates statement gains one predicate: the memory's key and current content hash are among the pairs that at least `readers` readers were served in the window. The count there includes the writer and is kept to 20 names a pair, so it selects a superset. The bound of 1,000 candidates applies after it. So a rule is `truncated`, and its run refused as `rule_too_wide`, when more than 1,000 memories have enough readers with their writer counted, even when fewer meet the condition. The read covers the source namespace's memory receipts in the monthly parts of the window, and only those under the rule's `key_prefix` when it states one: the prefix is a range of the receipts' sort key.
2. One keyed read then names the readers of each candidate's key and content hash, at most 21 a pair, which decides 20 readers other than the writer. The read names each candidate's pair, so it answers at most one row a candidate, however many earlier contents of a key were served. The pairs are bound a form field a statement, 64 KiB of them at most, half of what ClickHouse accepts in one parameter by default (`http_max_field_value_size`, 128 KiB): 1,000 candidates with 100-byte keys are read in three statements, and a pair is in one of them. A candidate whose readers without its writer are too few is dropped before any exclusion or outcome is computed: it is not counted in `matched`, not listed and not counted under a reason.

Every statement of both reads runs under the caller-shaped read ceilings, and a statement past a ceiling answers how to ask for less: a shorter window or a narrower rule. Of the rule's other conditions, only a `key_prefix` narrows the receipts the first read covers; any of them narrows the second, which reads by candidate. No reader's name and no reader count is in an answer.

The Python form of the conditions ignores `served_to`. A head the authority returns is judged by its own columns and then by the receipts of its own content hash, and a row whose content changed between the evaluation and its write is refused as `changed`, as for any rule: the content hash is what binds a memory to its receipts.

A match selects a memory for a proposal. It approves nothing and grants nothing.

### Exclusions

A candidate that a rule never copies is reported `refused`, with the first code that applies. An excluded candidate is refused before the bound of undecided proposals counts the new matches, so it takes none of the rule's 25 places:

| Code              | The source memory                                                                                                                                            |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `pending_review`  | Is a proposal, or a rejected one.                                                                                                                            |
| `not_served`      | Is superseded, conflicted, a duplicate, expired, past its `valid_to`, or in a status other than `active`.                                                    |
| `sensitive`       | Is graded `high`. Its `content_sha256` is blank in the answer.                                                                                               |
| `redacted`        | Is redacted.                                                                                                                                                 |
| `type_not_copied` | Is a `profile` or a `definition`.                                                                                                                            |
| `is_a_copy`       | Is a copy from another namespace: a copy of a copy would name the copy as its source, and the first source's edits, deletion and erasure would not reach it. |

### Outcome

Every other candidate is judged against the destination. One statement reads what the destination holds at the candidates' keys, under its name and its derived shadow's, deleted rows included, with no value. It answers at most three rows a key: the namespace's own row under each name first, live ones before deleted ones, which is where a copy is filed, then one row of another identity, a live one when any exists, and of the live ones one the caller's label scope of the destination admits first. Those rows decide every outcome below, so the answer does not grow with the agents, users and sessions that hold a key. It reads ClickHouse under both storage authorities.

A copy is filed under the identity `(org, namespace, '-', '-', '-', source key)`, in the destination itself or, when its label names a namespace, in the destination's derived shadow ([the copy's label](#the-copys-label)). This source's copy is the row at that identity, under either name, whose `cross_promoted_from_memory_id` and `cross_promoted_from_namespace` name the source memory, whoever made it: a copy made with `memory.copy_to` counts. When both names hold one, a live one answers before a tombstone, such as the tombstone a change of the copy's label left under the other name. Both names can hold a live copy: the owner's run proposes the source beside an accepted copy under the other name that its caller is not served, since a proposal retires no fact ([what a run writes](#what-a-run-writes)). Of two live copies the one that holds a fact answers, then the one under the name that sorts first, so every preview and run that reads both judges the key alike, whatever order the statement returns them in.

| At the key in the destination                                 | Same `content_sha256` as the source | Another hash                                      |
| ------------------------------------------------------------- | ----------------------------------- | ------------------------------------------------- |
| Nothing, or only deleted rows that are not this source's copy | `would_apply`                       | `would_apply`                                     |
| A live row that is not this source's copy, under any identity | `refused`, `collision`              | `refused`, `collision`                            |
| This source's copy, deleted                                   | `refused`, `removed`                | `would_apply`                                     |
| This source's copy, `rejected`                                | `refused`, `rejected`               | `would_apply`                                     |
| This source's copy, `proposed`                                | `noop`, `pending`                   | `would_apply`: it replaces the undecided proposal |
| This source's copy, any other status                          | Counted in `already_copied`         | `noop`, `diverged`: the copy is kept              |

A source memory stored without a content hash is not known to hold another text than its copy. While the destination holds its deleted, rejected or undecided copy, it is `refused` with `removed`, `refused` with `rejected` or `noop` with `pending`, whatever hash the copy carries, and its served copy is `noop` with `diverged`. A redacted copy is one whose text was removed from the destination, and a run writes nothing over it. An `anonymize` expiry leaves the copy the hash of its marker, which says nothing of the source's text; `memory.redact` keeps the copy's hash, and a source edited since can still hold the text it removed. The statement answers each row's `redacted_at`, and a deleted, rejected or undecided copy that is redacted answers as one with the source's hash, whatever the source holds. An accepted one answers by its hash, as any accepted copy does: the shell an expiry left is `noop` with `diverged`.

When the destination holds this source's copy and another live row at the key, the copy answers first where a run would write nothing, and a run that would write is refused with `collision`. When two candidates share a key, the first that a run would write keeps the key, and every other one is refused with `collision`: a candidate that carries no removal entry before one that carries a removal, and then the first in candidate order. Every reader of the source reads a memory that carries no removal entry, so within a run neither its key nor its place in the bound depends on a memory some reader of the source does not read. A run writes the matches in that order too, and a refused write's place goes to the next deferred match in it ([refusals and failures](#refusals-and-failures)).

Every row at the key is read, whoever asks, and the same statement says which rows the caller's label scope of the destination admits. The copy that answers for a candidate is its live copy under either name, or else its latest tombstone.

A person's preview and the owner's run judge the key as their caller is served it. A row the caller is not served, such as a labelled row stored in the derived shadow under a set the caller does not read, or a row under the destination's own name that carries a removal the caller does not hold, is no row for them: a copy of the source, a redacted one too, answers for no candidate, and no such row holds the key against one, whatever identity holds it. The candidate's outcome, the counts, the reasons and `target_memory_id` are the ones beside no such row. A run proposes the source as over none: over a copy the caller is not served, under a new id, and beside another memory the caller is not served, which it leaves as it is, unless that memory is where the copy would be stored, as the write finds (below, and [what a run writes](#what-a-run-writes)). A later run that reads the proposal finds it undecided and writes nothing. Under the ClickHouse authority another replica reads a new label set only after its next watermark poll (`acl_watermark_poll_seconds`), so a run there inside that window may not read a proposal just written under a new set, and proposes the source again over it: one more version and audit row, while no answer depends on a row the caller is not served.

A run with nobody present judges every row. A scheduled run has no caller, and a requested run writes on the owner's standing: judged by its service account's label scope, each requested run would propose again over every copy the account does not read, a rejected or accepted one included. A service account's preview judges every row too, so it predicts the account's run. There an outcome that a copy the requester is not served decided is answered as a live row of another identity at the key is, `refused` with `collision` and no `target_memory_id`, and counted so in `refused` and `reasons`, and a live row the requester is not served that is not the source's copy refuses the candidate as `collision`, as one it reads does. A new match judged beside such a copy, or deferred, names no `target_memory_id`.

At the write, an outcome that a copy the caller is not known to read decided is `refused` with `collision`: a copy written after the evaluation read the key, a lock or a pin on a copy the caller is not served, or in a requested run the hidden copy judged again. Another memory at the copy's identity, under the name the copy is stored in, is the one row a write cannot leave as it is: the copy would replace it, and a run replaces only the source's copy. So such a row refuses the proposal as `collision` whether or not the caller is served it, as a memory written there after the evaluation read the key does, and a person's preview answers `would_apply` for that candidate where the run answers `collision`. The answer, the audit row and the run record of that case are the ones of a memory written there since the evaluation, which the caller reads. Any other write outcome keeps its status and reason and names no such copy: a source that changed, a label the copy cannot be stored under, the destination's blacklist and a write that failed come from the source, the caller's own labels or the write, and would be answered the same with no copy at the key. The audit row of a call counts each outcome as its caller was answered, and a scheduled run's row as the run made it ([answer](#answer)).

A preview judges exclusions and outcomes from what the statements read, and probes no row again.

### The rule's copies

One aggregate statement reads the copies the rule's runs wrote: the live rows of the destination, under its name and its derived shadow's, at the copy identity whose `source_trace` starts with `copy_rule:<rule_id>@` and whose `cross_promoted_from_namespace` is the rule's source. It answers the count the bound is judged by, which a run's record keeps too, the count of each label's bound, two counts the answer serves and one bounded list. The served counts and the list cover only the copies the caller's label scope of the destination admits: a labelled copy the caller is not served is in none of them. A scheduled run, which has no caller, reads the plain filter of the destination: the copies under the destination's own name.

- The copies still `proposed` that every reader of the destination reads, whoever asks: those under the destination's own name with no label set and no removal entry. This is the bound: a rule holds at most 25 of them. An evaluation that finds `n` reports `25 - n` new matches as `would_apply` and every other one as `noop` with `deferred`: the matches that carry no removal entry first, then the others, each in candidate order. So a run writes at most `25 - n` proposals of any label. A run hands the place of a write it refuses to the next deferred one, unless the write was of a copy some reader of the destination does not read and something other than the blacklist or a kind's row refused it ([refusals and failures](#refusals-and-failures)). The bound is a constant, since a setting would let one namespace queue more than its reviewers read. It counts no copy some reader of the destination does not read, so such a copy takes no place under it. A label's bound, in the next item, can still defer a match in a run's answer. The [run record](#run-record) keeps this count, with the proposals the run wrote, and every viewer of the destination reads it. The statement also answers the ids of those copies, as many as the bound: a run writes only while the rule holds fewer, so a proposal written over one of them is counted once.
- Every other copy still `proposed`, under both names, whatever the caller reads, counted by its label: the name it is stored under, its label set, its entries and its removals. Each label holds at most 25 of the rule's undecided proposals, a bound of its own, which a run judges when it writes a copy, once the copy's label is computed ([what a run writes](#what-a-run-writes)). The readers of a copy read every other copy of its label, so whether it is written depends on no copy they do not read. A copy that replaces or supersedes an undecided proposal every reader reads, the copy the evaluation judged it beside, waits for no label's bound, so a label holds at most 25 beside the proposals every reader reads that its copies replaced. A match the bound defers is `noop` with `deferred` in the run's answer and keeps its place, and so does a match whose write of such a copy is refused, a refusal of the blacklist or of a kind's row apart aside ([refusals and failures](#refusals-and-failures)): no place a run hands on turns on a label's bound, so which proposals of another label are written does not either. The answer's deferral is what remains. Its caller may not read that label: the owner, whose copy's label can name a removal or a namespace the owner is not served, and a requester who reads the source learn from such a match that the rule holds 25 proposals of a label they do not read ([labels](labels.md)). No count of the run record depends on it ([who reads the reason](#who-reads-the-reason)), and the run's audit row carries the label whatever its bound decided ([answer](#answer)), so only a reader of the label, who can count its proposals, is served the row. A reviewer who reads some labels sees at most 25 undecided proposals of the rule that every reader reads and 25 of each label they read, so no label fills the queue of a person who reads it. No count of the answer serves these counts.
- `pending`: the copies still `proposed` that the caller is served.
- The accepted copies the caller is served whose source memory is not among the candidates: the source was deleted, edited out of the conditions, or moved out of the caller's read scope. Each is counted in `noop` and in `reasons` as `stopped_matching`, and the first 100 are listed after the candidates. Such a row names the copy in `target_memory_id` and the source memory by id alone, with a blank agent, session and hash, since the source was not read. The copy is kept: a rule proposes copies and never deletes one. A truncated evaluation leaves these out, because a source past the first 1,000 is not known to have stopped matching.

### Answer

The answer carries the rule's `revision`, `from_namespace` and `conditions_sha256` (the sha256 of the stored conditions), `dry_run`, the counts, `truncated`, `reasons` and `rows`:

- `matched` is the number of candidates evaluated. `would_apply`, `applied`, `failed`, `noop`, `refused` and `already_copied` add up to `matched` plus `reasons.stopped_matching`.
- `pending` is the number of the rule's undecided proposals the caller is served, before the call wrote.
- `reasons` counts the `noop`, `refused` and `failed` rows by code.
- `rows` lists the candidates that are not already copied, in candidate order, then the copies whose source stopped matching, at most `limit` (1 to 1,000, default 100). A run lists every `applied` row, past `limit` too. A row has the source memory's key, agent, session, id and content hash, its `status` and `reason`, and `target_memory_id` when the destination holds this source's copy that the caller is served, a deleted one included, or for a proposal written, the id of that proposal.

No memory text is in the answer. The counts cover only memories the caller reads, and the keys, ids and hashes are of source memories the caller reads.

The audit row records `rule_id`, `revision`, `conditions_sha256`, `from_namespace`, `dry_run`, the counts, `pending`, `reasons` and `truncated`:

- The row of a preview, of the owner's run and of a requested run counts the destination as its caller was answered. A copy the caller does not read is no copy for a preview or the owner's run, and an outcome such a copy decided in a requested run is `refused` with `collision`, as in the answer, so the row names no such copy and no such copy withholds it from its caller's own `audit.list`. Its count of copies that stopped matching is the caller's, as the answer's is.
- A scheduled run has no caller. Its row counts what every row at a candidate's key decided, and its count of copies that stopped matching covers the stopped copies under the destination's own name ([the rule's copies](#the-rules-copies)).
- Either row's `pending` counts the undecided proposals every reader of the destination reads, not the caller's count the answer gives.
- The row carries in `row_labels` the label of each labelled copy whose state it counts and of each proposal written. The copies whose state it counts are each copy that decided an outcome other than a collision (a collision says nothing of a copy), including the copy a write judged the key again beside or found locked or pinned, and each stopped copy the row counts. It carries too each label a write of a run computed for a copy some reader of the destination does not read, whether or not the caller reads it. A write computes the copy's label before it judges that label's bound, so the row carries the label whether the bound deferred the match or not, and which readers it is served to turns on no label's bound. `audit.list` serves the row only to a reader whose label scope admits every label, as it serves any audit row of a labelled row ([labels](labels.md#audit-rows-of-labelled-rows)), so such a label withholds the row from a caller who does not read it.
- The row carries no label of a candidate, so no memory of the source withholds it from a viewer of the destination, who reads what the run did there whatever the source holds. Its counts over the source are answered only to a reader of the source who holds every removal entry of it ([who reads a run's record](#who-reads-a-runs-record)).

A preview's row holds no key, id or hash of a memory. A run's row lists each proposal written in `applied_rows`, by the source's key, the copy's id and the content hash copied.

### Who reads a run's record

The audit row is written in the destination and counts memories of the source. A count over a namespace is that namespace's data, so the row is answered in two forms:

- A caller with the viewer role on the rule's source who holds every removal entry of the source, with the org's removals read and within `label_removals_max`, reads the subject as stored. The check of the role is the one a read of the source takes, made once for each source among the rows of one read, and a restricted source leaves the restricted-access audit row. The entries held are those of the caller's label scope of the source, the scope a read of the source takes, taken once for each source the caller reads among the rows of one read (`copy_rule_audit.counted_sources`). A candidate is never a row of the source's shadow, so the shadow's label sets play no part. The answer is the source's, the same for every run of it: one that followed what a run counted would tell a reader of the source whether that run matched a memory it does not read.
- Every other reader of the destination, a reader of the source who lacks a removal entry of it among them, reads `rule_id`, `revision`, `conditions_sha256`, `dry_run`, `applied`, `pending`, `applied_rows`, `trigger`, `executed_as` and `authorized_by`, `from_namespace: ""`, and `source_counts: "withheld"` in place of `matched`, `would_apply`, `failed`, `noop`, `refused`, `already_copied`, `truncated` and `reasons`. The kept fields record a write into the destination and who made the run: each entry of `applied_rows` names a proposal that exists there. `failed` counts source memories whose write left no row there, so it is the source's. The row stays visible, and the source's name is withheld as the rule list withholds it.

The audit rows of `memory.copy_rule.set`, `memory.copy_to` and `memory.cross_promote` name the source in `from_namespace` too, and are answered with it blank to the same callers, as is the source row's `from_memory_id` that a `memory.cross_promote` row holds; the rest of their subject is as stored. The ledger rows of those calls keep `from_namespace` among their arguments, and a run's ledger row keeps its answer's as `out_from_namespace`; `erasure.export` answers both blank to the same callers, and beside a blank `from_namespace` it answers the row's `_sha256` blank, since that digest of the call's arguments covers the name; no other answer serves a ledger row's arguments.

`audit.list`, `erasure.export` and the audit tail of `namespace.snapshot` answer by the caller, as the snapshot's memory rows keep their lineage. A subject that cannot be parsed is answered as the mark alone, a source whose check fails is treated as one the caller does not read, and a field the projection does not know is dropped. The stored row is not changed, and `row_hash` covers the stored subject: `audit.list` answers it as `''` beside a subject that leaves the source's name, its counts or the source row's id out.

## Run

`memory.copy_rule.run` with `dry_run: false` proposes each new match. A service account's call is a run [with nobody present](#runs-with-nobody-present). For every other caller, after checks 1 and 2 above and before any memory is read, it checks, in this order:

1. The caller is a signed-in person. Otherwise 403 `AUTH_INSUFFICIENT`.
2. The caller is the rule's `owner`. Otherwise 403 `AUTH_INSUFFICIENT`: an administrator who does not own the rule previews it and decides what it proposed.
3. The body names `revision`. Otherwise 422 `VALIDATION_FAILED`.
4. `revision` is the rule's stored revision. Otherwise 409 `PRECONDITION_FAILED`, naming the revision to preview: the owner runs the conditions they looked at.
5. The rule is enabled. Otherwise 409 `PRECONDITION_FAILED`.

The evaluation is the preview's. A rule that selects more than 1,000 memories is refused with 422 `VALIDATION_FAILED` and `reason: rule_too_wide` before the destination is read: a run never covers a part of what a rule selects.

### What a run writes

Each `would_apply` candidate is written by itself, in the order the candidates take a place in the bound ([outcome](#outcome)), through the function `memory.copy_to` builds its row with. Before the write:

1. The destination's blacklist is applied to the value the evaluation read. It reads only the destination and the value, never a row some reader does not read or the copy's label, so it comes before any label's bound, for a match that would wait with no write too.
2. The source memory is read again in the read scope and the label scope of the run: the caller's for the owner's run, the whole namespace and the owner's label scope for a run with nobody present, with the requester's label scope too for a requested one. A source that is gone, that a label scope leaves out, or that is another row than the one evaluated (another id, or the same id in the source's shadow), is `refused` with `changed`, and so is one that holds another text or other label columns, is now excluded or no longer meets the conditions.
3. The copy's label is computed from the source row ([the copy's label](#the-copys-label)). A label that cannot be stored refuses the write, and so does one that would store a decision's or another kind's row in the destination's derived shadow (`kind_row_apart`). A copy some reader of the destination would not read waits, `noop` with `deferred`, when the rule holds 25 undecided proposals of its label and the evaluation judged it beside no undecided proposal every reader reads, before the destination is read ([the rule's copies](#the-rules-copies)); a copy the run writes counts there once its insert is sent, so one whose answer is lost holds a place of its label. On ClickHouse that is past every refusal before the insert, so a write the fences refuse holds none; under the Postgres memory authority the commit's admission comes after it, so a write the commit refuses holds one for the rest of the run, which holds the label's bound early, never late. Within a run a copy's label follows from the source memory's name and label columns, so the run keeps the label of each copy it labelled, and a later match whose source has the same name and label columns waits for a full label with no write: no read of the source and no label computation.
4. The heads at the copy's identity under both names are read with sequential consistency and judged again by the outcome table, for the owner's run less the rows its caller is not served, except another memory under the name the copy is stored in, which the copy would replace ([outcome](#outcome)). An outcome that writes nothing is the row's outcome.
5. A lock or a pin on a live row the copy would replace or supersede, under either name, refuses the write, served to the caller or not, as either refuses `memory.copy_to`.

The copy is one row at `(org, namespace, '-', '-', '-', source key)`, under the name its label decides, with `status = 'proposed'` and `requires_review = 1`. Its `actor` is the owner (`human:<subject>`), its `source_trace` is `copy_rule:<rule_id>@<revision>`, and `cross_promoted_from_memory_id` and `cross_promoted_from_namespace` name the source. It keeps the source's value, type, tags, sensitivity, validity anchors, grounding and attestation, except the grade and references of a `cited` source, and resets what `memory.copy_to` resets. It carries the source's `expires_at`, `on_expire` and `expire_reason` when that expiry anonymizes the source, and starts a sensitive row's retention window, as a `memory.copy_to` copy does ([writer-set expiry](../features/memory/retention-and-erasure.md#writer-set-expiry)). In a ClickHouse destination with its own `retention_days` the table TTL, not the expiry sweep, ends the copy: once a merge applies the TTL after the copy's `expires_at`, no row is left at the key, and a later run proposes the source again if it is still served then. A copy over this source's undecided or rejected copy keeps that copy's `memory_id` when the caller is served that copy, as a scheduled run, which has no caller, always is. A copy over one the caller is not served, or over a deleted one, takes a new id, so no answer or audit row names a copy the caller does not read. The copies the caller is not served keep their versions in the key's history, as any version a write lands above does.

Runs of one rule write one at a time. A run holds a claim on the rule from before the evaluation until its last write, so it counts the undecided proposals after every earlier run wrote, and the bounds of 25 hold when two runs start together. A run that finds the claim held does not wait: it answers 503 `OVERLOADED` and writes nothing. The claim is not renewed. A run that has not ended 48 seconds after it took the claim is stopped with 503 `BACKEND_UNAVAILABLE`; the proposals it wrote stay and the next run counts them. The proposal being written when the run is stopped can be left without its `memory.copy_to` audit row.

The insert holds the key to the head it read under the name it stores the copy in, under the fences every memory insert takes, and a live version under the other name is superseded once the copy is in, before the answer: one the caller is not served as work the request does not count ([labels](labels.md#one-current-version-per-key)). An accepted version under the other name, and another memory there, either of which the owner's run writes beside only when its caller is not served it, stay live whatever lock or pin they hold: a proposal retires no fact and supersedes only the source's copy. Runs of two rules over one source at once write one copy of it: the second finds the head moved and its row is `failed`, or reads the first's proposal and answers `noop`, `pending`.

### The copy's label

A run's copy carries no label column of its source's as stored: it computes its own (`labels.label_for_copy`, [labels](labels.md#lapsed-removals)). The rule runs on its owner's standing, whoever asked for the run, so the copy is labelled as the owner's `memory.copy_to` of the source row would be: under the person rules, with the destination's facts as the owner's `memory.set` reads them. Its evidence is every entry of the source row's label, the namespace of every removal the row carries, lapsed or not, and the namespaces the source's default label names. The source namespace itself joins them only where the destination labels people's writes (`label_person_writes`); elsewhere the owner's own reach of the source stands in for it, as for any write of theirs. The removal rules of the destination decide what becomes a removal: a namespace its default label names, one granted to the public, or one granted to everyone in the org while the public does not reach the destination.

- A copy whose label names no namespace is stored in the destination with the removals it computed. A copy of an unlabelled row of a namespace with no default label, into a destination that does not label people's writes, is such a copy: it is served to the destination's readers and reviewers as any proposal there.
- A copy whose label names a namespace is stored in the destination's derived shadow with its label columns, after its label set and removal entries are written. A reader of the destination who cannot read every namespace of the label is not served the copy, in the proposals listing or by key.
- A label that names an access mirror, or more namespaces than `write_label_max_namespaces`, cannot be stored: the row is `refused` with `derived_from_mirror` or `label_too_wide`. A source row whose label carries restricted items is refused with `derived_from_mirror` too: a copy does not carry items ([outcomes](./labels.md#outcomes)).
- A copy keeps its source's type and tags. A decision's, requirement's, hypothesis's or experiment's row, or one tagged a decision, is stored in its namespace beside its typed record, which a redaction pairs with the namespace's versions, so a copy of one whose label names a namespace or a person is not written: the row is `refused` with `kind_row_apart` ([typed records](./labels.md#typed-records)). Such a row cannot be copied apart here, and the owner narrows the rule's type, key prefix or tags, or has the destination's default label cover the source. It is judged by the source row and the copy's label before the destination is read, so the reason says nothing of what the destination holds. A copy of such a row whose label names neither is written in the destination.

`memory.copy_to` and `memory.cross_promote` compute their copy's label the same way, as the caller's write into the destination: under its writer rules and the destination's facts as its `memory.set` reads them. A person's copy leaves the source namespace itself out where the destination does not label people's writes; every other copy, a bot's among them, names it. What a reader of the row needs beside it always travels. They refuse a copy of a decision's or another kind's row whose label names a namespace or a person with 422 `label_too_wide`, `detail.cause` `record`, naming the label's namespaces, before anything is written.

Each written copy leaves a `memory.copy_to` audit row with the source and copy ids, `proposed: true`, `copy_rule: <rule_id>@<revision>`, the run's `trigger`, `executed_as` (the copy's `source_trace`) and `authorized_by` (the owner). The run's own audit row lists the same copies.

### Write checks

A run's write is a copy, not a `memory.set`. It runs these checks of the write path:

- The destination's blacklist.
- The copy's label: one that cannot be stored is not written (`refused`, `label_too_wide` or `derived_from_mirror`), nor is a decision's or another kind's row whose label would store it in the destination's derived shadow (`refused`, `kind_row_apart`).
- The refusal of a deleted value: a text deleted from the destination is not written again (`refused`, `removed`).
- The hold of an unfinished erasure of the destination, and the review fence of the insert.
- The lock or the pin on a row the write would replace or supersede (`refused`, `held`).

It does not run conflict surfacing, duplicate detection or the pinned-peer check: the reviewer who accepts the proposal decides whether it belongs beside what the destination holds.

### Refusals and failures

One row's refusal never fails the run. The row's `status` and `reason` say what happened:

| Error of the row's write                           | `status`  | `reason`                    |
| -------------------------------------------------- | --------- | --------------------------- |
| 403, 409, 422 or 423                               | `refused` | The error code, lower case. |
| 422 with `reason: forgotten`                       | `refused` | `removed`                   |
| 422 with `reason: label_too_wide`                  | `refused` | `label_too_wide`            |
| 422 with `reason: label_too_wide`, `cause: record` | `refused` | `kind_row_apart`            |
| 422 with `reason: derived_from_mirror`             | `refused` | `derived_from_mirror`       |
| 423                                                | `refused` | `held`                      |
| Anything else, such as a 503 on a head that moved  | `failed`  | The error code, lower case. |

A `failed` row wrote nothing, and the next run tries it again. The server log names the key, the code and the request id.

A `refused` row stores no proposal, so a run hands its place to the next row the bound deferred, in the order the candidates take a place in the bound ([outcome](#outcome)), and writes that row, at most 25 times a run. A run attempts at most 50 writes inside its claim and stores no more proposals than the room the bound left. A `failed` row keeps its place, for the next run to try again, and so does a row whose copy's label holds its bound of 25 undecided proposals, which is `noop` with `deferred`. A refused write of a copy some reader of the destination does not read keeps its place too, unless the destination's blacklist refused it or its label stores a kind's row apart, both of which every run judges before any label's bound: any other such write was attempted only because its label had room, so handing its place on would let that label's bound decide which later row is written, a copy of another label among them. So a place is handed on only by a blacklisted row, a kind's row stored apart, or a refused write of a memory for which the run knows no copy labelled for only some readers of the destination, and no label's bound decides any of them. Rows every run refuses of those kinds take no place a later candidate needs until a run has handed on 25.

The cost falls on the other refusals of a labelled copy that repeat in every run: a collision at the write with a memory the caller does not read, a lock or a pin on a copy the write would replace or supersede, whether the caller reads it or not, and a value an earlier deletion in the destination refuses (`removed`). The evaluation judges none of them, so such a match is `would_apply` in every run, takes the same place by key, is refused again after its label had room and keeps that place. None of them can come before the label's bound as the blacklist does: the collision and the lock turn on rows at the key the caller may not read, and the deletion's refusal is judged inside the insert's fence. Enough such matches, 25 less the undecided proposals every reader reads, stop every later match of the rule in every run until its conditions are narrowed or the rows at those keys change; each run is still recorded `ran`, and each such row is answered `refused`. A preview writes nothing and reports the deferred rows as the bound left them. It computes no label, so it reports a match whose label holds its bound as `would_apply`, and the run defers it.

A rule that holds `served_to` cannot be evaluated without its receipts, and nothing then reads as "no match":

| What happened                           | A preview or the owner's run                                                    | A scheduled or requested run                                                 |
| --------------------------------------- | ------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| Read receipts are off                   | 422 `VALIDATION_FAILED` with `reason: usage_unavailable`.                       | Recorded `refused`, `usage_unavailable`. It is due again one interval later. |
| The evaluation's read of receipts fails | The backend's error as it is; a statement past a ceiling names what narrows it. | Recorded `failed`, `usage_unavailable`. It is due again in an hour.          |

Neither reads a memory past the failure or proposes anything, and neither falls back to the rule's other conditions. `memory.copy_rule.set` refuses to store conditions that hold `served_to` while receipts are off, with the same 422. A save that leaves a stored rule's conditions as they are stores none and is not refused, so the rule's owner can pause it, resume it or change its schedule: a paused rule, or one with no schedule, records no run. The receipts predicate is part of the candidates statement, so any other failed evaluation of a rule that holds `served_to` is recorded `usage_unavailable`; for a rule without it the code is `error`. A label scope or label state the run reads that is unverified (`LabelStateUnavailable`) is recorded `standing_unverified` for either rule.

### Who decides

An administrator can enable [publication of team copies](curator.md#publication-of-team-copies)
for a topic and key prefix. The member must opt in on both the rule and the memory.
Passing grades can then publish a copy without human verification. Independent
review keeps the decision with a person.

A proposal a run wrote is decided with `memory.proposal_decide`, by the content hash the reviewer read. The independence check compares the reviewer with the row's stored `actor`, which is the rule's owner. Where the destination requires independent review, the owner cannot accept what their rule proposed; where its review rule is off, the owner accepts it on their own call (their own token, from the dashboard, the CLI or an SDK), recorded `self_accepted` with no verifier. A service account accepts none. Any other administrator of the destination accepts or rejects it. Until then the copy is a proposal like any other: search and recall do not serve it, a viewer of the destination reads it by key or in the proposals listing with `status: proposed`, and `memory.set`, `memory.update` and `memory.promote` at its key do not change it.

An accepted copy keeps its `source_trace`, so the copies of one revision are found by it: a `memory.apply` preview with the filter `source_trace: "copy_rule:<rule_id>@<revision>"` lists them, and a second call that names the previewed rows deletes them (`loom memory apply --source-trace copy_rule:<rule_id>@<revision> --action delete --out <file>` saves the preview, and `loom memory apply --from <file> --apply` sends the second call).

The marker says that a rule's run wrote the row's text. A request cannot write it: a `source_trace` starting with `copy_rule:` is refused on every write that takes one, and `namespace.restore` drops it from a payload row. A row that holds another text than the run wrote does not keep it: `memory.update` and `memory.update_by_id` drop it when they store another text, `memory.set` stores its caller's trace in its place, and a copy of a rule-made copy into another namespace drops it. A `memory.pin` that restates the copy's text and names no trace keeps the marker, with the copy's class and resource id where it names no other, so the rule's evaluation counts such a pinned copy among its copies; a pin that names a trace or stores another text stores its caller's trace. A row that lost the marker keeps its lineage columns, so the outcome table judges it as this source's copy, and it is not counted among the rule's undecided proposals. `memory.proposals` answers `copied_from` and `copy_rule` for a row that has both the marker and the lineage, and neither field for any other row. A caller who does not read the source gets `copy_rule` alone, as the rule list withholds the source's name and serves the rule.

### What a run does not propose again

| The destination holds                                  | The next run                                                                                |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------- |
| The undecided proposal                                 | `noop`, `pending`                                                                           |
| The accepted copy, source unchanged                    | Counts it in `already_copied`                                                               |
| The copy, deleted, source unchanged                    | `refused`, `removed`                                                                        |
| The copy, rejected, source unchanged                   | `refused`, `rejected`                                                                       |
| A deleted or rejected copy, source edited              | Proposes the new text, unless that text was deleted from the destination                    |
| A deleted, rejected or undecided copy that is redacted | `refused` with `removed` or `rejected`, or `noop` with `pending`, whatever the source holds |
| The accepted copy, source edited                       | `noop`, `diverged`: the copy is kept                                                        |

The destination holds the copy under its own name or, for a labelled copy, its derived shadow's; a run reads both.

One statement counts the copies people removed ([counting copies a person removed](#counting-copies-a-person-removed)).

Removing a copy does not undo what was read while it was served. An erasure of the source namespace deletes the rule and does not reach the copies in the destination: a copy is the destination's row, and the destination's own erasure covers it.

## Runs with nobody present

A rule whose owner consented to a [schedule](#schedule) is run by [the worker](#the-worker) when it is due, and by a service account that asks. Both make the same run. What starts the run is no authority for it: the run reads the source as its owner reads it now and writes the proposals on the owner's standing, copies what the rule selects at the consented revision, and cannot be widened by anything the caller sends. A requester can narrow it: a requested run reads no memory of the source the requester's label scope leaves out. A rule nobody scheduled is not run this way, and neither is a rule before it is due.

### Who may ask

`memory.copy_rule.run` with `dry_run: false` admits a service account that holds writer on the destination, the operation's role. `revision` is optional for it and checked when sent. A preview is the same for every caller, and the owner's own run is the [run](#run) above: it names its revision and ignores the schedule and the due time, and it is stored as the rule's [last run](#run-record), which the next scheduled run is due one interval after.

### The order of the checks

After the rule is found, and before any memory is read:

| Order | Check                                                                         | Refusal                                               |
| ----- | ----------------------------------------------------------------------------- | ----------------------------------------------------- |
| 1     | `revision`, when sent, is the rule's stored revision.                         | 409 `PRECONDITION_FAILED`, naming the revision.       |
| 2     | `copy_rule_runs_enabled` is on ([the switch](#the-switch)).                   | 409 `PRECONDITION_FAILED`.                            |
| 3     | Every live replica has the run table ([rolling upgrades](#rolling-upgrades)). | 503 `OVERLOADED` with `retry_after_s: 30`.            |
| 4     | The rule's run claim is free.                                                 | 503 `OVERLOADED`: another run of the rule is writing. |
| 5     | The rule, read again under the claim, has a live schedule.                    | 403 `AUTH_INSUFFICIENT`.                              |
| 6     | The rule is due, by its run row read under the claim.                         | 409 `PRECONDITION_FAILED` with `next_due` (UTC).      |

A refusal records nothing and writes no audit row. The 403 of check 5 is given to a caller who already holds the operation's role on the destination and could list the rule.

A rule is due when it never ran, when its interval has passed since its last run's start, or one hour after the start of a run recorded `failed` ([what the list answers](#what-the-list-answers)). The rule and its run row are read under the claim, so of two requests at once one makes the run and the other is refused: with 503 while the claim is held, with 409 after it.

### What a run does

A run that passed the checks is made and recorded, whatever happens next, and the call answers 200 with its `outcome` and `reason` ([outcomes and reasons](#outcomes-and-reasons)):

1. Stored conditions this build cannot evaluate end the run as `refused`, `conditions_unreadable`. A preview and the owner's run answer 422 for the same rule.
2. [The owner's standing](#the-owners-standing) is read. `restricted`, `owner_revoked` and `owner_lost_access` end the run as `refused` with the verdict as the reason; `unverified` ends it as `failed`, `standing_unverified`, and so does an owner's label scope of the source that cannot be checked ([candidates](#candidates)). No memory is read and nothing is proposed.
3. The rule is evaluated and its new matches are proposed, by the code of the owner's run, with the same bounds: 1,000 candidates, 25 undecided proposals that every reader of the destination reads and 25 of each label, the rest deferred. The source is read as the owner reads it now: the whole namespace, less the rows filed under a user and the rows the owner's label scope leaves out ([candidates](#candidates)). A requested run also leaves out the rows its requester's label scope leaves out. A rule that selects more than 1,000 memories ends the run as `refused`, `rule_too_wide`. A label scope or label state the evaluation reads that is unverified, the requester's of the source or the destination's (`LabelStateUnavailable`), ends it as `failed`, `standing_unverified`, with a warning in the server log. Any other failure of the evaluation ends it as `failed`, `error`, and the server log holds it with the rule's id.
4. An evaluation of a rule that already held 25 undecided proposals that every reader of the destination reads when the run started, so that nothing was proposed, is `waiting`, `deferred`. Every other evaluation that ended is `ran`, one that matched nothing new included, and one whose places all went to writes it refused, that failed or whose label held its bound, whose rows and `reasons` say why. The outcome is the same for every viewer of the destination, and no proposal a viewer does not read decides it: a labelled proposal counts under its own label's bound alone ([the rule's copies](#the-rules-copies)).

One row a memory may not be copied is `refused` with its code, as in the owner's run, and the rest are proposed.

The [run row](#run-record) is inserted when the run ends, under the claim: the rule's revision, the trigger (`request` for a service account's run, `schedule` for the worker's), the time the run started and the time of the insert, the outcome and reason, and the three counts. A `refused` or `failed` run records zeros. An insert that fails fails the call: the earlier row stays, so the rule is due again, and the next run finds this run's proposals in the destination and writes none of them twice.

### Why a proposal names the owner

A proposal a run writes carries `actor` `human:<owner>`: the person who authorized the rule, and not the token that asked for the run. Everywhere else the server sets a row's `actor` from the token. The exception is deliberate:

- The owner decided what is copied, by saving the conditions, previewing the revision and consenting to it. The service account decided only when.
- [The independence check](#who-decides) compares a reviewer with the stored `actor`. With the owner there, the owner's acceptance of what their rule proposed follows the destination's review rule as their own proposal does: refused under `independent`, recorded `self_accepted` under `off`. With the account there, the owner could accept their own rule's copies under either rule.
- The caller is not lost: the run's audit row and each proposal's `memory.copy_to` row are written under the account's subject, or under `process:copy-rule-runs` for the worker's run, with `trigger`, `executed_as` (the proposals' `source_trace`) and `authorized_by` (the owner). The row's `source_trace` names the rule and revision.

`source_class` is set as the owner's run sets it. A copy run accepts, updates and deletes nothing. The destination's [review and publication rules](#who-decides) govern the resulting proposals.

### What a requester reads

The run reads the source as the owner reads it, and only the memories the requester's label scope admits too ([candidates](#candidates)). The requester's own reach of the source decides what the answer shows, by the check a read of the source takes:

- A requester with the viewer role on the source gets the answer whole, with `source_counts: "served"`, the `outcome` and the `reason`, its counts and rows of the destination as its label scope reads them ([outcome](#outcome), [the rule's copies](#the-rules-copies)), except the proposals the run wrote, which are named and counted whatever the requester reads. A restricted source leaves the restricted-access audit row.
- Any other requester, and one whose reach cannot be checked, gets `source_counts: "withheld"`. `matched`, `would_apply`, `noop`, `refused`, `already_copied`, `truncated` and `reasons` are `null`, and so is `reason`. `rows` holds the proposals written that every reader of the destination reads, those stored under its own name with no label, and no other row, each with the source's key, id and hash and the copy's id, which the proposal in the destination holds, and a blank `agent` and `session_id`. `outcome`, `applied`, `pending`, `rule_id`, `revision` and `dry_run` are served: they describe the destination, `applied` counts the proposals `rows` holds, and `pending` counts the undecided proposals every reader of the destination reads. A proposal stored under a label is named and counted only to a requester who reads the source; the run record counts none. `failed` is 0, as [the list](#who-reads-the-reason) answers it: a failed write left no row in the destination, so it is the source's. `from_namespace` is blank, as the rule list answers it to that requester.

A run recorded `refused` or `failed` answers zeros and no rows; `truncated` is true only for `rule_too_wide`. A preview and the owner's run always answer `served`, with `outcome` and `reason` `null`: both require that the caller reads the source.

The run's audit row holds the source's counts whoever asked, the counts the answer withheld included, and [the projection](#who-reads-a-runs-record) decides who reads them; of the destination it counts what the requester was answered, `pending` aside ([answer](#answer)). Its subject gains `trigger` (`manual` for the owner's run, `request` for a service account's), `executed_as` and `authorized_by`; a preview's subject gains nothing. A scheduled run's row has the same fields with `trigger: "schedule"`, and counts what each copy decided ([answer](#answer)). `outcome`, `reason` and `source_counts` are not in the subject.

### The switch

`copy_rule_runs_enabled` (`LOOM_COPY_RULE_RUNS_ENABLED`, on by default, live) turns runs with nobody present off for the deployment. Off, the worker's pass reads no rule and a service account's run is refused with 409; an owner's consent is still stored, and the owner still runs the rule by hand. Each pass of the worker reads the setting, so a change holds at the next pass with no restart. `memory.copy_rule.list` answers the setting's value as `unattended_runs_enabled`. The default is on because a schedule exists only by an owner's consent: nothing runs until someone opts in.

### The worker

The worker `copy_rule_runs` (`server/memory/workers/copy_rule_runs.py`) runs each rule whose schedule is live when it is due. It is always registered and makes a pass every 15 minutes, and one minute after a pass that left due rules and moved them: a run reached the evaluation, or every recorded run was refused. It adds no second way to run a rule: each run is `run_unattended`, the run a service account asks for, with `schedule` as the trigger.

A pass does this, in order:

1. It reads [the switch](#the-switch). Off, the pass ends idle with the outcome `{"idle": "turned_off"}`.
2. It checks that every live replica has the run table ([rolling upgrades](#rolling-upgrades)). If not, or if the fleet cannot be read, the pass ends idle with `{"idle": "rollout"}`.
3. One statement names the due rules of every org and namespace, the longest due first, at most `copy_rule_runs_max_runs_per_pass` and one more: the rules whose schedule is live, joined to their run row, that never ran, whose interval has passed, or whose last run failed an hour ago or more. A run row that started before the rule was created is not counted. The statement returns each rule's `(org, namespace, rule_id)` and nothing else of it.
4. For each of the first `copy_rule_runs_max_runs_per_pass`, it makes the run. The run takes the rule's claim and reads the rule and its run row again by their key, so a pause, an edit, a delete or a schedule turned off since the statement stops it, and a rule another pass or a request ran since is not run again. These are counted as `skipped`.

The run is the one described above: the owner's standing, the whole-namespace read in the owner's label scope less the rows filed under a user, 1,000 candidates, 25 undecided proposals that every reader reads and 25 of each label, proposals under the owner's name. A rule that holds 25 undecided proposals that every reader reads proposes nothing and is recorded `waiting`, `deferred`; it is due again one interval later, and reviewers deciding some of its proposals is what lets a later run propose more. The worker accepts, rejects and withdraws nothing, and it never writes a rule's row.

Failures:

- An attempt that ends `failed` is made again after one second, once, before anything is recorded. What is still `failed` is recorded once, and the rule is due again one hour after that run's start. The run row is stored under the rule's claim, whose work time is bounded, so the second attempt is made only when the first failed within 18 seconds of the claim being taken, and it is cut after 18 seconds: the first failure is then the one recorded.
- A run recorded `refused` is due again one interval later, like a run that ran: the list tells the owner, and the worker does not try it every hour.
- An error raised out of a run, such as a run row that could not be stored, is counted in `errors` and the pass goes on with the next rule. The rule's earlier row stays, so it is due at the next pass, and that run finds the proposals already written and writes none again.
- A statement of the pass itself that fails ends the pass as a failed pass.

Bounds: a pass makes at most `copy_rule_runs_max_runs_per_pass` runs (50) and starts no run once `copy_rule_runs_pass_seconds` (60) have passed; a run in flight ends inside its claim of 120 seconds. Each pass reads both settings when it starts. A pass that a bound ended with due rules left is behind when it moved them: a run recorded `ran` or `waiting`, or every recorded run was `refused`. The next pass then starts `copy_rule_runs_behind_interval_seconds` (60) after it ends instead of 15 minutes, also when another rule's run raised. A pass whose recorded runs all failed, or failed beside refusals, waits the 15 minutes: most refusals are decided before live memory is read, so they do not show that a store which may be down answers. Loom Lite sets the behind interval to 900 and keeps the 15-minute cadence, since requests and workers share its one process. The settings are in the [configuration reference](../reference/configuration.md).

Runs are sequential in one leader per deployment or cell, a hard limit whatever the settings. A pass makes n = min(max runs, pass seconds / run seconds, rounded up) runs, lasts about n run times and then waits the behind interval, so a cell makes at most about `n * 3600 / (n * run_seconds + behind)` scheduled runs an hour. With the defaults, 1-second runs give about 1,600 an hour and 25-second runs about 80; slow runs, not the run bound, set the worst case. With more due, rules run late, the longest due first, and none is dropped; more cells serve more.

The pass keeps nothing in the process and stores no cursor: what is due is read from the two tables at each pass. Two passes at once, during a lease handover or a deploy, read the same rules; the claim lets one run each rule and the other finds it being run or not due.

The outcome of a pass, on its `loom.worker_status` row and at `GET /v1/admin/workers.status`:

| Field                                 | Meaning                                                                              |
| ------------------------------------- | ------------------------------------------------------------------------------------ |
| `rules`                               | The due rules the pass read, at most `copy_rule_runs_max_runs_per_pass`.             |
| `runs`                                | The runs made and recorded.                                                          |
| `ran`, `waiting`, `refused`, `failed` | Those runs by recorded outcome.                                                      |
| `skipped`                             | The rules the read under the claim stopped: no live schedule, not due, or being run. |
| `errors`                              | The runs that raised.                                                                |
| `stopped_at`                          | `runs` or `seconds` when a bound ended the pass, else empty.                         |
| `still_due`                           | The due rules read and not reached. Above zero, work was left for the next pass.     |

A pass that made no run is idle.

A scheduled run is ended by no request, so `run_unattended` writes its `memory.copy_rule.run` audit row itself, after the run row, for every recorded outcome. The row's actor is `process:copy-rule-runs`, a pipeline actor that names no principal and can review nothing. Its subject has the fields a requested run's has, with `trigger: "schedule"`, and counts what every copy decided, with the label of each labelled copy it counts ([answer](#answer)). Each `memory.copy_to` row of the run carries the same actor, trigger, `executed_as` and `authorized_by`.

## Run record

`loom.memory_copy_rule_runs` holds one row a rule: its newest run, of any kind. The row is inserted once, when the run ends, and the rule's next run replaces it. Whatever makes the run writes the row and never writes the rule's own row, so a run cannot undo a pause. [The worker](#the-worker) and a service account's `memory.copy_rule.run` write the table ([runs with nobody present](#runs-with-nobody-present)), and so does the owner's own run, under the rule's claim, with the trigger `manual` and the outcome `ran`, or `waiting` with `deferred` ([outcomes](#outcomes-and-reasons)). An owner's run that fails answers its error and records nothing, and one whose row cannot be stored logs a warning and answers as made: its proposals are written. Storing a schedule runs nothing, and a preview writes no row. `memory.copy_rule.list` reads it.

The audit log is not this record: it is read by time and outlives the rule, and it holds one row for each run where this table holds the newest.

### The row

A row holds what the run did in the destination:

| Column                      | Holds                                                                             |
| --------------------------- | --------------------------------------------------------------------------------- |
| `revision`                  | The rule's revision the run evaluated.                                            |
| `trigger`                   | `schedule`, `request` for one run asked for, or `manual` for the owner's own run. |
| `started_at`, `finished_at` | When the run started and ended.                                                   |
| `outcome`, `reason`         | How the run ended and why, from the closed set below.                             |
| `applied`                   | Proposals the run wrote that every reader here reads.                             |
| `failed`                    | Memories that carry no removal entry whose write failed.                          |
| `pending`                   | Undecided proposals every reader here reads, as the run found them, plus its own. |
| `from_namespace`            | The rule's source, so that the erasure of a source namespace finds the row.       |

It holds no memory value, key or id, and no person or service account. Its one count over the source, `failed`, counts only memories that carry no removal entry, and only a reader of the source is answered it ([who reads the reason](#who-reads-the-reason)). Who asked for a run is on its audit row.

### Outcomes and reasons

| Outcome   | Reason                  | Meaning                                                                                                                                      |
| --------- | ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `ran`     | blank                   | The run evaluated the rule and proposed what the bound allowed.                                                                              |
| `waiting` | `deferred`              | The rule already held 25 undecided proposals that every reader reads when the run started; nothing was proposed.                             |
| `refused` | `owner_lost_access`     | The owner no longer reads the source or writes the destination by a grant, or no longer reads a namespace the default label of either names. |
| `refused` | `owner_revoked`         | The owner was revoked or deactivated after the consent.                                                                                      |
| `refused` | `restricted`            | The source or the destination, or a namespace the default label of either names, is restricted.                                              |
| `refused` | `rule_too_wide`         | The rule selects more than 1,000 memories.                                                                                                   |
| `refused` | `usage_unavailable`     | A condition on recorded reads cannot be checked: read receipts are off.                                                                      |
| `refused` | `conditions_unreadable` | The stored conditions hold one this build does not know.                                                                                     |
| `failed`  | `standing_unverified`   | The owner's access could not be read, or a label scope or label state the run reads is unverified.                                           |
| `failed`  | `usage_unavailable`     | The read of recorded reads failed.                                                                                                           |
| `failed`  | `error`                 | Any other failure; the server log holds it.                                                                                                  |

The set is closed in the store: a row with another trigger, or with a reason its outcome does not take, is not built. On the wire `trigger`, `outcome` and `reason` are plain strings, so a build serves a code that another build wrote.

### What the list answers

`memory.copy_rule.list` answers two fields on each rule:

- `last_run`: `revision`, `trigger`, `started_at`, `finished_at`, `outcome`, `reason`, `applied`, `failed` and `pending`, or `null` for a rule that never ran.
- `next_due`: when the rule is next due to run unattended. A time in the past means the rule is due.

| The rule                               | `next_due`                              |
| -------------------------------------- | --------------------------------------- |
| Has no live [schedule](#schedule)      | `null`                                  |
| Is scheduled and never ran             | The consent time                        |
| Last ran with any outcome but `failed` | The last run's start plus `every_hours` |
| Last ran with the outcome `failed`     | The last run's start plus one hour      |

The retry of a failed run is paced by the hour and not counted. The answer of `memory.copy_rule.set` leaves both fields `null`.

The list makes one read of the table for a call, by the ids of the rules it lists, at most 100, and none for a namespace with no rule. A read that fails fails the call: a rule whose run state could not be read is never answered as one that never ran.

### Who reads the reason

The times, the revision, the trigger, `applied` and `pending` describe the destination, and every viewer of the destination reads them. So `applied` and `pending` count only proposals every reader of the destination reads, those under its own name with no label set and no removal entry: `applied` the ones the run wrote, and `pending` the undecided ones the run found and the ones it wrote, a proposal written over one it found once. Neither depends on who ran the rule or who reads it, and a labelled proposal, which a viewer outside its set does not read, is in neither: a run that wrote only labelled proposals is recorded `ran` with `applied` 0, as a run that matched nothing new is. The outcome is answered to every viewer too: `waiting` is decided by the bound alone, which counts only proposals every reader of the destination reads ([runs with nobody present](#runs-with-nobody-present)). `failed` counts source memories whose write left no row in the destination, so it is the source's. The record counts in it only the failed writes of memories that carry no removal entry, which every reader of the source reads, and the list answers it only to a reader of the source: every other caller reads `failed` 0. Of those it leaves out a failed write when a write of the run, before or after the failure, labelled the copy of a memory with the same name and label columns as a copy some reader of the destination does not read. So a run whose writes of such memories all fail before any copy of them is labelled counts each of them. A reader of the source reads the whole count, the failed writes of memories that carry a removal included, in the run's answer, and in its audit row where it holds every removal entry of the source ([who reads a run's record](#who-reads-a-runs-record)). Neither `applied` nor `failed` depends on a memory that carries a removal: a match that carries none takes its key and its place in the bound first ([outcome](#outcome)). Nor does any count of the record depend on a labelled proposal an earlier run wrote. The bound counts none. `applied` counts only proposals every reader reads, and the copies of matches that carry no removal entry all carry one label, so either each of them is such a proposal, which no label's bound defers, or none is. `failed` counts no write of a copy labelled for some readers only, whose attempt can turn on its label's bound. `pending` counts a proposal every reader reads as replaced when a write replaced or superseded it, and such a write waits for no label's bound, in its own place or in one a refusal handed on, which no label's bound decides either ([refusals and failures](#refusals-and-failures)). A reason can say that the source is restricted or what the owner can no longer reach, so `last_run.reason` is answered to:

- the rule's owner;
- a caller with the viewer role on the rule's source;
- every caller of a deployment with sign-in off.

Every other caller reads `reason: null`. There is no stand-in code, so a code a later build adds is withheld the same way. The check is the one that decides whether the list names the source, made once for each distinct source in the list. A check that cannot be made withholds the reason and does not fail the list.

### A run older than its rule

A rule deleted and saved again under the same id gets a new `created_at`. A run that started before it belongs to the deleted rule: the list answers `last_run: null`, and a schedule on the new rule is due at its consent time. Deleting a rule deletes no run row; the row leaves with the erasure of either namespace the rule names. The list reads the rows of the live rules' ids only, so the rows of deleted rules never crowd out a live rule's row.

## Counting copies a person removed

A run [does not propose again](#what-a-run-does-not-propose-again) a text a person deleted from the destination. How often that rule applies on a deployment depends on how often people remove copies. No operation, command or dashboard figure answers that: a list hides deleted rows, and a deleted copy no longer says which rule proposed it. An operator reads it from the database with one statement, for one organization:

```sql
SELECT replaceRegexpOne(namespace, '~derived$', '') AS namespace,
       countIf(NOT tombstoned) AS live_copies,
       countIf(deleted) AS removed_copies,
       countIf(deleted AND startsWith(last_live_trace, 'copy_rule:')) AS removed_rule_copies
FROM
(
    SELECT toString(namespace) AS namespace,
           argMax(tombstoned_at IS NOT NULL, version) AS tombstoned,
           argMax(updated_at, version) AS head_updated_at,
           argMax(source_trace, version) AS head_trace,
           argMaxIf(updated_at, version, tombstoned_at IS NULL) AS last_live_updated_at,
           argMaxIf(source_trace, version, tombstoned_at IS NULL) AS last_live_trace,
           tombstoned AND head_updated_at > last_live_updated_at
               AND head_trace != 'superseded:label' AS deleted
    FROM loom.memory_versions
    WHERE org = {org:String} AND cross_promoted_from_memory_id IS NOT NULL
    GROUP BY namespace, agent, user_id, session_id, memory_key
)
GROUP BY namespace WITH TOTALS
ORDER BY namespace
SETTINGS max_execution_time = 60
```

Save it in a file and run it with the ClickHouse client as a read-only user, binding `org` every time:

```console
$ clickhouse-client --param_org=<org> --queries-file removed-copies.sql
```

The statement is outside Loom's API, so no token scopes it: the `org` parameter is its tenant bound. It reads keys, versions, times, the lineage column and `source_trace`, and nothing of a memory's value. It writes nothing. It carries its own `SETTINGS` clause, which a session at `readonly = 2` allows and a session at `readonly = 1` refuses. It reads one organization's range of the history, since `org` leads the table's sort key, and ends after 60 seconds at most.

| Column                | Counts                                                                                                                           |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `namespace`           | The namespace that holds the copies, its derived shadow's counted with it. The totals row (`WITH TOTALS`) is the organization's. |
| `live_copies`         | Copies whose newest version is not a tombstone.                                                                                  |
| `removed_copies`      | Copies a person removed.                                                                                                         |
| `removed_rule_copies` | Removed copies whose last live version carries a rule's origin, `copy_rule:<rule>@<revision>`.                                   |

An organization with no copy answers no namespace row and a totals row of zeros.

How the statement reads:

- **A copy** is a key whose history holds a version with copy lineage, `cross_promoted_from_memory_id`: what `memory.copy_to`, `memory.cross_promote` and a rule's run write. A key's state is its newest version that carries the lineage.
- **It reads the version history**, `loom.memory_versions`, not the current rows. A delete blanks the tombstone's `source_trace`, so which rule proposed a deleted copy is only on its last live version. An erasure deletes the history of the namespace it erases, so an erased namespace is in no column.
- **No `FINAL`**: `version` is in the table's sort key and each aggregate takes the newest version of a key, so a version stored twice counts once.
- **`tombstoned_at IS NOT NULL` is what is aggregated**, never the nullable column: an aggregate skips a `NULL` argument, so `argMax(tombstoned_at, version)` would answer the time of an earlier delete for a key that is live again.
- **Removed by a person** (`deleted`): the key's newest version is a tombstone whose `updated_at` is later than that of its last live version, and whose own trace is not `superseded:label`. A version a caller meant to write stamps `updated_at`, and maintenance carries it forward (`written_now`, `server/memory/store/rows.py`).
- **Both names of a destination**: a copy whose label names a namespace is stored in the destination's derived shadow (`<namespace>~derived`, [the copy's label](#the-copys-label)). A key is read under each name apart, and the outer query counts both under the destination's name. A labelled write or copy that stores a key under one name tombstones its live version under the other with the trace `superseded:label`, which keeps the lineage: that tombstone is the key's move, not a removal.

| A copy that                                                                                                                             | Counts as                                                                                                           |
| --------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| is served, waits as a proposal, or was rejected as one                                                                                  | `live_copies`                                                                                                       |
| was deleted with `memory.delete`, from the dashboard, or by `memory.apply` with the `delete` action                                     | `removed_copies`, and `removed_rule_copies` when its last live version's trace names a rule                         |
| was removed by `memory.delete_version` of its current version, or by `memory.move` with `keep_redirect: false`                          | `removed_copies`, likewise                                                                                          |
| was removed by a namespace rollback                                                                                                     | `removed_copies`, likewise                                                                                          |
| was removed and is live again: a run proposed its edited source after a delete, or `memory.restore` brought back a copy a sweep removed | `live_copies`                                                                                                       |
| expired and was swept                                                                                                                   | None                                                                                                                |
| was merged into another row by `memory.consolidate`                                                                                     | None                                                                                                                |
| was removed by `memory.clear`, or as the losing row of a duplicate's resolution                                                         | None                                                                                                                |
| was superseded under one name of the destination by a labelled write or copy of its key under the other                                 | None: the version the write or copy stored under the other name counts there, as a copy when it carries the lineage |
| was erased with its namespace                                                                                                           | None: its history is gone                                                                                           |

Any other removal is classified by the same test: a tombstone that stamps `updated_at` counts, unless its trace is `superseded:label`, and one that carries it does not.

What the figure says and leaves out:

- `removed_copies / (live_copies + removed_copies)` is the share of copies a person removed. `removed_rule_copies` is the number of removed copies that a rule's run proposed and that still held the run's text. A run refuses each with `removed` while its rule selects the unchanged source. A run refuses the same way every deleted copy of a source at the namespace's own row, one made with `memory.copy_to` or removed by a sweep or a merge included, so the column is not the number of `removed` refusals.
- It counts keys, not deletes: a copy deleted, proposed again and deleted again counts once.
- A `memory.clear` is a person's act and is not counted: its tombstone carries `updated_at`.
- A copy deleted within the second of its last write is not counted: `updated_at` holds whole seconds.
- A copy whose history was erased is not counted.
- With a retention window on the history (`LOOM_RETENTION_MEMORY_DAYS`, or a namespace's `retention_days`), every version of a key leaves the history N days after the key's first write, so a copy older than the window is counted only until a merge removes its versions ([configured retention](../features/memory/retention-and-erasure.md#configured-retention)).
- Under the Postgres memory authority the history in ClickHouse trails the authority by the writes not yet delivered ([storage authority](storage-authority.md)), and so does the figure.

## Storage

`loom.memory_copy_rules` is a `ReplacingMergeTree(version)` keyed by `(org, namespace, rule_id)`, with no partition and no TTL. It is in ClickHouse today under both storage authorities; the [storage layout](storage-layout.md#the-clickhouse-tables) names the store it is planned for. A row holds the revision, the owner, `enabled`, the source namespace, the conditions, when the rule was saved first and when it last changed, and a tombstone time for a deleted rule. Three columns hold the [schedule](#schedule): `schedule_hours` (0 for none), `schedule_revision` and `schedule_consented_at`. Every save writes a whole row, so a row written without them stores no schedule.

Every read is a `FINAL` read on the full sort-key prefix with sequential consistency, and no read is cached, so a pause or a delete holds at the next call on every replica. A namespace holds at most 100 live rules. A save is three reads and one insert, four reads for a new rule, which also counts the namespace's live rules. A list is one read of the rules and, for a namespace that holds one, one read of their run rows and one viewer check for each distinct source. A preview is one read of the rule and three reads of `loom.memory`, and no insert. A run adds a claim on the rule and, for each proposal it writes, two point reads, one insert and one audit row, for at most 25 proposals a call, and up to 25 refused writes a run. Every write it attempts, and every match that waits with no write, first checks the destination's blacklist, which reads nothing while the blacklist's in-process cache is fresh. A write the blacklist refuses reads nothing more; any other refused write adds the read of its source and the reads made before its refusal: the label state for a label refusal, the heads at the copy's identity for a refusal that reads them, and the insert's fences for one refused there. A match its label's bound defers costs the read of its source and the label state when it is the first of its source's name and label columns, and the blacklist check alone after that: a rule whose matches' copies all carry one full label costs a run one read of a source and one label computation beyond its evaluation, and a blacklist check for each match given a place. It ends with its run row: a read of the live replicas' schema versions, a read of the rule's next run version and one insert. The capacity reading of `loom doctor --capacity` counts the operation's requests with the bulk writes, since one request writes many rows. The candidate read and the read of the rule's copies each cover the whole `(org, namespace)` range of their namespace, less what a sort-key column or a skip index on a condition leaves out, so their cost follows the size of that namespace. With lazy materialization, which ClickHouse applies by default on local disks and, from 26.8, on object storage, the source read takes the sort and filter columns of every row in the range and whole rows only for the 1,001 candidates it returns. Without it, the source read takes whole rows for the range.

`loom.memory_copy_rule_runs` has the same engine and key, with no partition and no TTL: one row a rule id, replaced by the rule's next run and deleted with either namespace ([run record](#run-record)). It is in ClickHouse under both storage authorities. Its two reads by key are `FINAL` with sequential consistency: one rule on the full key, and the rules of one list on the `(org, namespace)` range bounded by their ids.

[The worker](#the-worker)'s statement is the one read of both tables outside an `(org, namespace)` range: it joins the rules whose schedule is live to their run rows, in every org, and returns the keys of the due ones. It is not sequentially consistent, and it decides no run: each run decides again from the two reads by key.

Neither table is counted when a namespace's name is checked for reuse. A rule a later owner of the name finds copies nothing, and any administrator of the namespace deletes it. A run row is read only beside a live rule of its id, and one that started before that rule was saved is ignored.

## Erasure

A namespace erasure deletes every rule stored in an erased namespace and every rule that reads from one, tombstones included, in the saga step `copy_rules.delete`. The same step deletes the run rows by the same predicate, before the rules: the row of every rule stored in an erased namespace and of every rule that reads from one, a deleted rule's included. The step is the last of the namespace steps, so a rule saved while the saga ran is deleted by it. A save is not fenced against an erasure of its namespace: a rule stored after the step is configuration with no memory content, which the next erasure or an administrator's delete removes.

A rule's row holds namespace names, typed conditions and a principal's subject, and a run row holds times, counts and codes. Neither holds a memory value, so the residue census counts neither table. A user erasure leaves `owner`, a principal's identifier, in place, and has nothing to remove from a run row, which names no person.

## Rolling upgrades

The migration that creates `loom.memory_copy_rules` is additive. A replica of the previous build answers the four operations as unknown and has no erasure step for the table, so `memory.copy_rule.set` stores nothing until every live replica, in every deployment on the store, runs that migration: no rule exists while an older build can run an erasure. `list`, `delete` and `run` are not gated: none stores a rule, and `run` answers 422 for a rule whose conditions this build cannot parse.

A replica of a build that only previews ignores `dry_run` and `revision`: it answers a preview, names both fields in `ignored_args` and writes nothing, so a run sent to it proposes nothing and the caller sees why. That build does not refuse a `source_trace` starting with `copy_rule:`. A row a request wrote with that trace is not counted as a rule's copy unless its lineage also names the rule's source, and it does not change what a run proposes.

The migration that adds the three schedule columns is additive. A replica of a build without them reads a rule with its own column list and serves it without `schedule` and `executed_as`. Its save, pause and delete write a whole row without the columns, which stores their defaults and so ends the schedule, and it names `schedule_hours` and `schedule_revision` in `ignored_args`. Nothing is gated: an older replica can only end a schedule, and `loom copy-rule schedule` fails when the answer names `schedule_hours` as ignored. A replica of a build without the audit projection answers a run's audit row whole to every reader of the destination while it serves; the dashboard reads both forms.

The migration that creates `loom.memory_copy_rule_runs` is additive. A replica of a build without it never reads or writes the table, serves a listed rule without `last_run` and `next_due`, and has no erasure step for the table. So a writer of the table first checks that every live replica, in every deployment on the store, runs that migration, and writes no row otherwise: no run row exists while an older build can run an erasure. The list is not gated: it writes nothing.

A service account's run is that writer: it answers 503 `OVERLOADED` with `retry_after_s: 30` until every live replica has the table. The worker is the other: its pass reads no rule until then. A replica of a build without the worker runs no schedule, and nothing it reads changes. A replica of a build without runs with nobody present refuses a service account's run with 403 and writes nothing. In the answer of `memory.copy_rule.run`, `matched`, `would_apply`, `noop`, `refused`, `already_copied`, `truncated` and `reasons` can be `null`, and `source_counts`, `outcome` and `reason` are added. A preview and the owner's run still answer every count, so a client of the previous build reads them as before; only a service account that does not read the source, or whose reach of it cannot be checked, gets a `null`.

`served_to` is one more key of the stored conditions, with no schema change. The conditions model refuses unknown keys, so a replica of a build that does not know the condition refuses a save that names it (422) and reads a stored rule that holds it as unreadable: `list` serves it with `readable: false`, its preview and its owner's run answer 422, and that build's worker records `refused`, `conditions_unreadable` and proposes nothing. The next run by a build that knows the condition replaces that record. Nothing is gated: no build evaluates such a rule as the conditions that remain. A rule stored without the condition keeps its text, its hash and its revision.

The bound of the proposals every reader of the destination reads and each label's bound change no stored form. A replica of the previous build counts every undecided proposal of the rule under one bound of 25, labelled ones included. Runs of one rule take turns under its claim on both builds, so a run on this build can leave the rule more than 25 undecided proposals in all: the previous build's runs of it then propose nothing and are recorded `waiting`, and this build's runs go on proposing up to its bounds. The previous build hands on the place of every refused write and judges the blacklist after the destination's heads, where this build judges the blacklist first and keeps the place of a refused write of a copy some reader does not read that the blacklist or a kind's row did not refuse. A record the previous build writes counts in `failed` every failed write of a memory that carries no removal entry; one this build writes leaves out those of a name and label columns whose copy the run labelled for only some readers of the destination.

A rollback leaves the stored rules and the proposals in place, and the schedule columns and the run rows unread. A run row holds counts and codes only, and stays until its namespace is erased on the newer build. A proposal is an ordinary `proposed` row, which the previous build's `memory.proposal_decide` decides. On the previous build, a person's preview or an owner's run refuses a candidate as `collision` beside a live row of another identity, or another memory at the copy's identity under either name, that its caller does not read. On this build such a preview answers `would_apply` beside each of them, since a preview computes no label and does not know which name the proposal would be stored in, and such a run proposes the source beside each of them but another memory under the name the proposal is stored in, which it refuses as `collision` at the write. A rule the newer build left with more than 25 undecided proposals in all proposes nothing on the previous build until reviewers decide enough of them. See the copy rules rule, the copy rule schedule rule, the copy rule run record rule, the rule on an owner's run, the rule on the rows a caller is not served and the rule on the bounds of undecided proposals in [rolling upgrades](rolling-upgrades.md#the-rules).

## Source entry points

- `server/memory/api/ops_copy_rules.py`, `server/memory/api/models_copy_rules.py`: the operations and their wire models.
- `server/memory/app/copy_rules.py`: the handlers, the fleet gates, the run's checks and the bound, and who is served the reason of a last run.
- `server/memory/app/copy_rule_unattended.py`: `run_unattended`, the run with nobody present, its row, its retry and a scheduled run's audit row.
- `server/memory/workers/copy_rule_runs.py`: the worker's pass and its bounds.
- `server/memory/app/copy_rule_standing.py`, `server/auth/authz.py` (`claims_reach`): the owner's standing.
- `server/memory/app/copy_ops.py`: `copy_one`, the write of one proposal.
- `server/memory/domain/copy_rules.py`: the conditions, the stored form, the bounds, when a schedule is live, the outcomes and reason codes of a run, when a rule is next due, and the fields of a run's audit subject that every reader of the destination reads, and those that name a copy's source.
- `server/memory/app/copy_rule_audit.py`, `server/erasure/domain/failure_reason.py`: which sources the reader of a copy's audit and ledger rows reads, whether it holds every removal entry of the source (`counted_sources`), and the subject and arguments as that reader gets them.
- `server/memory/domain/copy_outcome.py`: the exclusions and the outcome of one memory.
- `server/memory/domain/delete_marks.py`: the `copy_rule:` trace and the refusal of it on a request.
- `server/memory/store/copy_rules.py`: every statement on the rule table, the read of the due rules, the candidate read and the read of a rule's copies.
- `server/memory/store/copy_rule_runs.py`: the run row and every statement on the run table.
- `sdk/python/loom/cli_copy_rule.py`: `loom copy-rule save`, `pause`, `resume`, `delete`, `run`, `schedule`, `list` and `runs`; `runs` reads `audit.list`.
- `server/memory/store/reads.py`: `rows_at_keys`, the destination read.
- `server/erasure/store/steps_ledgers.py`: the erasure step.

## Related

- [Namespaces and sharing](../features/namespaces-and-sharing.md#copy-rules)
- [Without the dashboard](../guides/without-the-dashboard.md)
- [Storage layout](storage-layout.md)
