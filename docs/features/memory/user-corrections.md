---
description: Record the turns where a person tells their coding agent it was wrong, as private events next to the memory the agent was served.
seo:
  title: User corrections in coding sessions
---

# User corrections

A coding plugin's session capture records each turn where the person tells the agent that
something it did, said or suggested was wrong and says or plainly implies what is right
("no, use pnpm, not npm") as a user-correction event. A bare refusal ("no", "skip that",
"not now") says nothing about what is right and is not one.
An event is private to the person who said it and the namespace's admins. It names the
memory the session was served that the correction contradicts, when there is one. This
page covers what is recorded, which memories the extractor sees to name the contradicted
one, the switches, and who reads an event.

A user correction is not a memory. The capture still extracts the instruction as a fact
when it holds beyond the session; the event records that the agent had to be corrected.

## What is recorded

A capture that counts user corrections ([switches](#switches)) is extracted with the
coding-session prompt ([extraction](extraction.md)) followed by a section that asks for a
second key beside `facts`: `user_corrections`, one item per current user turn that corrects
the agent. The section says the key changes nothing about `facts`, and every other capture
is sent the coding-session prompt alone. The same model call answers both keys, so a capture
costs no extra call. Each item names the turn, a `subject` in snake_case (`package_manager`), what was wrong and
what to do instead (each at most 80 characters, one line), and, by index into the memories
the extractor was shown, the memory it contradicts and a memory that already states the
instruction.

The server checks each item before it records anything:

| Check                                                                         | Dropped as          |
| ----------------------------------------------------------------------------- | ------------------- |
| The turn is a user turn of the window                                         | `turn`              |
| It answers an assistant turn (the last of `last_messages` for the first turn) | `no_assistant_turn` |
| It does not start with `loom:` (a plugin switch line)                         | `switch_turn`       |
| The subject is 3 to 80 characters of `a-z`, `0-9` and `_`                     | `subject`           |
| It says what to do instead                                                    | `instruction`       |
| No earlier item of the reply names the same turn                              | `second_item`       |

Each drop is counted in the `loom.memory.drops` metric under the stage `user_corrections`.

A capture writes two kinds of rows to `loom.memory_user_corrections`:

- one `turn` row for each user turn the extractor examined (not empty, not a switch line);
- one `correction` row for each item that holds.

The turn rows are the denominator of a correction rate: a window whose reply did not carry
the `user_corrections` list writes no row at all, so it reads as "no data" rather than as
a window with no correction. Each such reply counts the drop `corrections_key_missing`.

An event carries the identity tuple of the capture, its session (which is also the
session's [Conversations](../conversations-and-sessions.md) thread) and the turn's `msg_id` and evidence
row, so it opens the turn it came from. A replayed or re-extracted window writes the same
`event_id` again and replaces its rows: a turn counts once.

## Which memories the extractor sees

To name the memory a correction contradicts, the extractor needs that memory in its prompt.
A capture window over 1,200 characters is shown none of the namespace's nearest memories,
which covers nearly every session capture. A capture that counts user corrections is
therefore also shown the heads of up to 8 memories the session was served:

1. the keys the plugin kept for the session (`served_keys` on `memory.set_from_messages`);
2. the keys the session's reads served under its run, from [read receipts](../../architecture/read-receipts.md):
   the session start pack, prompt recall and file context.

Of those keys, the ones whose row shares a word with what the user said in the window are
shown, the most shared words first. A head is the row's first 200 characters, read under the
caller's read scope; a row marked high sensitivity, a value that reads high, and a session or
branch row of another line of work are never shown. A session-only row is marked
`[this session only]`, as the nearest rows are.

The heads are a list of their own. The extractor sees them after the nearest rows, but the
hash dedup, the premise and forget steps read the nearest rows only. A head can be another
agent's row, so a forget entry's link to a head that is not one of the capture's own
candidates retires nothing; the entry's own key still does.

## Switches

A capture counts user corrections only when all of these hold. When one does not, its
extractor is not asked for them, it is shown no served heads, and it writes no row:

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
value, `null` when it was never set. Each replica reads the switch at most once a minute. A
switch that cannot be read counts nothing. A `namespace.register` that a build without user
corrections serves, during a rollback to it, resets a stored `false` to `null`: after
rolling forward again, check `user_corrections` on the namespaces that turned counting off
and set it again ([rolling upgrades](../../architecture/rolling-upgrades.md)).

An SDK caller of `memory.set_from_messages` sends no `count_user_corrections` and writes no
event.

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

`counting` in the answer says whether captures in the namespace count corrections now. The
author is the person behind the capture's credential, as `kind:subject`; a deferred capture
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

- [Extraction](extraction.md): the coding-session prompt.
- [Read receipts](../../architecture/read-receipts.md): what a session was served.
- [Memory architecture](../../architecture/memory-architecture.md#user-corrections): the table and its write path.
- [Rolling upgrades](../../architecture/rolling-upgrades.md): why no row is written until the fleet runs the migration.
