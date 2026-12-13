---
description: Record the turns where a person tells their coding agent it was wrong, as private events next to the memory the agent was served.
seo:
  title: User corrections in coding sessions
---

# User corrections

A session capture that sends `count_user_corrections: true` records each turn where the
person tells the agent that something it did, said or suggested was wrong and says or
plainly implies what is right ("no, use pnpm, not npm") as a user-correction event,
including a later turn that turns down an idea the agent suggested and names what to do
instead. A bare refusal ("no", "skip that", "not now") says nothing about what is right
and is not one; neither is a new instruction the agent could not have known, or the
person changing an instruction of their own that the agent followed.
An event is private to the person who said it and the namespace's admins. It names the
memory the session was served that the correction contradicts, when there is one. This
page covers what is recorded, which memories the corrections call sees to name the
contradicted one, the switches, and who reads an event.

A user correction is not a memory. The capture still extracts the instruction as a fact
when it holds beyond the session; the event records that the agent had to be corrected.

## What is recorded

A capture that counts user corrections ([switches](#switches)) makes one more model call,
the corrections call, at the same time as its fact extraction ([extraction](extraction.md)),
whose prompt and input stay the same whether or not the capture counts corrections. The
corrections call runs on the extraction model with a system prompt of its own, which ends
with the operator's [extraction policy](extraction.md#operator-extraction-policy) as the
fact call's does. It is shown the
[memories a correction can name](#which-memories-the-corrections-call-sees), then each user
turn that answers an assistant turn, after the last 800 characters of that assistant turn.
It answers `{"user_corrections": [...]}`, one item per correcting turn. Each item names the
turn, a `subject` in snake_case (`package_manager`), what was wrong and what to do instead
(each at most 80 characters, one line), and, by index into the memories it was shown, the
memory it contradicts and a memory that already states the instruction. A window with no
user turn after an assistant turn makes no call: no turn in it can be a correction. Its
tokens count in the capture's `tokens_in` and `tokens_out`, and its response-cache hits and
misses in `llm_cache_hits` and `llm_cache_misses`. A call that raises stops the other:
when the corrections call is held the fact call stops too and the capture waits whole, and
when the fact call fails the corrections call stops with it.

The server checks each item before it records anything:

| Check                                                                         | Dropped as          |
| ----------------------------------------------------------------------------- | ------------------- |
| The turn is a user turn of the window, not empty                              | `turn`              |
| It answers an assistant turn (the last of `last_messages` for the first turn) | `no_assistant_turn` |
| It does not start with `loom:` (a plugin switch line)                         | `switch_turn`       |
| The subject, stray `_` dropped, is 3 to 80 characters of `a-z`, `0-9`, `_`    | `subject`           |
| It says what to do instead                                                    | `instruction`       |
| No earlier item of the reply names the same turn                              | `second_item`       |

Each drop is counted in the `loom.memory.drops` metric under the stage `user_corrections`.

A capture writes two kinds of rows to `loom.memory_user_corrections`:

- one `turn` row for each user turn of the window (not empty, not a switch line);
- one `correction` row for each item that holds.

The turn rows are the denominator of a correction rate. A corrections call that fails,
times out or answers without a `user_corrections` list writes no row at all, so the window
reads as "no data" rather than as a window with no correction; the capture notes the
degradation `user_corrections_unread` and writes its facts as usual. A failure to record
the rows notes `user_corrections_record_failed`, and the capture stands: a read the rows
need (which memories the session was served, whether the namespace records, the
blacklist, the deleted values) that fails, or a write that fails or that the refusal
fence refuses after an erasure of their scope.

An event carries the identity tuple of the capture, its session (which is also the
session's [Conversations](../conversations-and-sessions.md) thread) and the turn's `msg_id` and evidence
row, so it opens the turn it came from. A replayed or re-extracted window writes the same
`event_id` again and replaces its rows: a turn counts once.

## Which memories the corrections call sees

To name the memory a correction contradicts, the corrections call needs that memory in its
prompt. It is shown the namespace's nearest memories that the fact extraction reads, and a
capture window over 1,200 characters reads none of them, which covers nearly every session
capture. The corrections call is therefore also shown the heads of up to 8 memories the
session was served:

1. the keys the plugin kept for the session (`served_keys` on `memory.set_from_messages`);
2. the keys the session's reads served under its run, from [read receipts](../../architecture/read-receipts.md):
   the session start pack, prompt recall and file context.

Of the newest of those keys (32 from each source), the ones whose row shares a word with
what the user said in the window are shown, the most shared words first. A head is the
row's first 200 characters, read under the caller's read scope; a row marked high
sensitivity, a value that reads high, and a session or branch row of another line of work
are never shown. A session-only row is marked `[this session only]`, as the nearest rows
are. Every served key, the older ones too, marks an event that names its memory as served.

Only the corrections call sees the heads. The fact extraction and every step after it (the
hash dedup, the premise and forget steps) read the nearest rows only, as for a capture that
does not count corrections.

## Switches

A capture counts user corrections only when all of these hold. When one does not, it
makes no corrections call, reads no served heads, and writes no row:

| Switch                                                                       | Off means                      |
| ---------------------------------------------------------------------------- | ------------------------------ |
| The capture sends `count_user_corrections: true` (a coding plugin's capture) | not counted                    |
| The capture is a coding plugin's session capture (a `source:` tag)           | not counted                    |
| `LOOM_MEMORY_EXTRACT_SESSION_CAPTURES` (default `true`, a model reads them)  | not counted anywhere           |
| `LOOM_MEMORY_USER_CORRECTIONS_ENABLED` (default `true`, live)                | not counted anywhere           |
| The namespace's `user_corrections` is not `false` (`namespace.register`)     | not counted in that namespace  |
| Every live replica runs the migration that adds the table                    | not counted until rollout ends |

A namespace admin turns counting off for a namespace with
`namespace.register(user_corrections=false)`; `namespace.get` and `namespace.list` show the
value, `null` when it was never set. The replica that serves the `namespace.register`
applies the change at once; every other replica reads the switch at most once a minute. A
switch that cannot be read counts nothing. A `namespace.register` that a build without user
corrections serves, during a rollback to it, resets a stored `false` to `null`: after
rolling forward again, check `user_corrections` on the namespaces that turned counting off
and set it again ([rolling upgrades](../../architecture/rolling-upgrades.md)).

An SDK caller of `memory.set_from_messages` that does not send `count_user_corrections`
writes no event.

## Who reads an event

`memory.user_corrections.list` answers the namespace's totals over the last `weeks` ISO
weeks (corrections not dismissed, and user turns examined) to every reader, and events only
to those who may read them:

| Caller                                    | Events (`shown`)       |
| ----------------------------------------- | ---------------------- |
| The person who said them (`scope="mine"`) | their own (`own`)      |
| A namespace admin with `scope="all"`      | every author's (`all`) |
| Any other reader                          | none (`totals`)        |
| A token narrowed below the namespace      | none (`totals`)        |

`counting` in the answer says whether a session capture in the namespace that declares it
counts corrections now: every switch above but the first two holds. The author is the person behind the capture's credential, as `kind:subject`; a deferred capture
keeps the person who sent it.

The excerpt of the correcting turn (its first 400 characters) is stored only while the
namespace records conversations. The blacklist blanks the claim, the instruction and the
excerpt of an event that matches a pattern, and so does a value its writer deleted; the event
still counts.

## Erasure

Every row reaches the table through the refusal fence, which holds the erasure lease, so no
row lands after an erasure of its scope. A user, session or namespace erasure deletes the
rows with the raw evidence they came from (`raw_evidence.delete`); a user erasure reaches the
rows filed under the capture's `user_id`. See [retention and erasure](retention-and-erasure.md).

## Operations

| Op                             | What it does                                                          |
| ------------------------------ | --------------------------------------------------------------------- |
| `memory.set_from_messages`     | `count_user_corrections` and `served_keys` declare a counting capture |
| `memory.user_corrections.list` | the namespace's totals and the events the caller may read             |
| `namespace.register`           | `user_corrections` turns counting off or on for a namespace           |

Fields: [operations reference](../../reference/operations/memory.md#memoryuser_correctionslist).

## Related

- [Extraction](extraction.md): the coding-session prompt, which the corrections call leaves as it is.
- [Read receipts](../../architecture/read-receipts.md): what a session was served.
- [Memory architecture](../../architecture/memory-architecture.md#user-corrections): the table and its write path.
- [Rolling upgrades](../../architecture/rolling-upgrades.md): why no row is written until the fleet runs the migration.
