# Chat app

The chat app (`chat_app/`, the `loom-chat-app` package) turns questions posted on a chat
platform into answers from Loom's assistant. It runs apart from the server, reaches Loom
only through the Python SDK's chat route, and keeps its own store of turns. This page
explains how a chat event becomes a turn, how replicas share the turns, and what the
store holds. Its configuration and commands are in the
[README](../../chat_app/README.md).

## Source entry points

- `chat_app/loom_chat_app/intake.py` (`take`, `run`): skips the events that ask nothing,
  stores the turn, then acknowledges the event.
- `chat_app/loom_chat_app/store/base.py` (`turn_id`, `NewTurn`, `Turn`, `Store`): the
  store protocol. `store/postgres.py` (`PostgresStore`) and `store/embedded.py`
  (`EmbeddedStore`) implement it; `store/migrations/<backend>/NNN_*.sql` hold the tables.
- `chat_app/loom_chat_app/scheduler.py` (`Scheduler`): the two pickers, lease renewal,
  the reaper, the retention sweep, the gauges and the drain.
- `chat_app/loom_chat_app/lifecycle.py` (`Runner.run_turn`, `Runner.post`,
  `Runner.finish`, `Runner.maintain`): one pass of one turn.
- `chat_app/loom_chat_app/inventory.py` (`load`, `ids`, `document`, `render`) and
  `chat_app/loom_chat_app/messages.yaml`: the message inventory.
- `chat_app/loom_chat_app/renderer/ir.py` (`Document`, `Payload`, `Rendered`): the
  neutral form of a message and the sealed payload every post takes.
- `chat_app/loom_chat_app/loom_client.py` (`LoomClient.answer`): the question to the
  assistant's chat route, with the turn id as its turn key. It yields the answer's
  events, `LoomEvent` (`Step`, `TextRetry`, `Chart` or `Final`); the stream is read
  without progress, so the one event is `Final`, the whole answer a post is built from.
- `chat_app/loom_chat_app/adapters/` (`base.Adapter`, `load`, `register`, `names`): the
  platform protocol, the adapter registry and `testing.MemoryPlatform`, the in-memory
  platform the tests run on.
- `chat_app/loom_chat_app/app.py` (`main`): one replica, until a stop signal or an
  error that ends intake.
- `chat_app/loom_chat_app/cli.py`: `chat-app serve`, `chat-app replay` and
  `chat-app forget`.

## Turns

A turn is one chat message the app answers. Its id is the SHA-256 of the platform,
workspace, conversation and message key. The event kind is not part of it, so a post
delivered both as a mention and as a direct message is one turn, and a redelivered event
finds the turn it already started (`INSERT … ON CONFLICT DO NOTHING`).

Intake commits the turn row first and acknowledges the event after it. When the store
cannot be reached, the event is not acknowledged and the platform delivers it again; the
turn id absorbs the redelivery. Acknowledging first would lose the question when the
write fails.

An event starts no turn, and is acknowledged at once, when it is not a mention, a direct
message or a follow-up in a thread, when a bot posted it, or when it is a system message.
The adapter maps its platform's message subtypes to neutral ones: `""` for a plain
message, `file` for one with a file and `broadcast_reply` for a thread reply also sent to
the conversation. Any other subtype is a system message.

Every turn row carries the adapter's name as its platform, the name `chat-app forget`
deletes by: an event that names another platform is logged as `event_refused` and
acknowledged without a turn, and a replica refuses to start an adapter that names itself
other than `platform.adapter`.

## Lifecycle

| State      | Entered when                                                                                                                                       | Next                           |
| ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ |
| `stored`   | intake stores the event; the reaper returns a turn whose lease lapsed; a retryable failure; `chat-app replay`                                      | `running` (admission pass)     |
| `admitted` | the admission pass ends; Loom answers that another request with the same turn key is running; a drain cancels an answering pass                    | `running` (answering pass)     |
| `running`  | a pick leases the turn                                                                                                                             | any other state                |
| `posted`   | the answer is posted, or an answer an earlier attempt posted is found                                                                              | removed by the retention sweep |
| `failed`   | the admission check refuses; the question was deleted; Loom or the platform refuses for good; Loom completed the answer and no post of it is found | removed by the retention sweep |
| `dead`     | a counted attempt fails, or a lease lapses, at `store.max_attempts`                                                                                | `stored` by `chat-app replay`  |

A turn runs in two leased passes:

- **Admission pass.** `pick_stored` leases the oldest due `stored` turn, with no order
  rule. The pass runs the admission check (which admits every turn) and never asks Loom
  or posts an answer. `mark_admitted` then returns the turn to `admitted`, and the pass
  is not counted as an attempt.
- **Answering pass.** `pick` leases the oldest due `admitted` turn that no earlier open
  turn of the same requester in the same thread holds back. The pass reads the question
  from the platform again, asks Loom, posts the answer and settles the turn `posted`.

Each replica runs up to `limits.inflight_per_replica` turns in each pass at once. After a
retryable failure the next attempt waits the error's `retry_after_s`, else
`5 × 2^(attempts − 1)` seconds, at most 60 seconds either way. A Loom failure is
retryable when the error is marked retryable, when no answer came or the response broke
off before its end (a status-0 `dependency` error, which the SDK does not resend; the
turn key makes a resend safe), and while the token file has held no usable token
(`NO_TOKEN`). Any other status-0 error is not retried: a refusal of the app's own
credential, or of a request the SDK will not send, settles the turn `failed` at once, as
a 401 does. A token the SDK refuses, such as one with a line break inside, counts as no
token: the app keeps the token it has and logs `token_refused` once for that version of
the file.

## Order

A requester's questions in one thread are answered in the order they were posted. The
adapter sets `thread_key` for each message:

- the thread root's key for a message in a thread;
- the message's own key for a top-level message in a channel, so a follow-up in its
  thread shares the key;
- `''` for a top-level message in a direct conversation, so the whole conversation is
  one ordering scope.

`pick` skips a turn while an open (`stored`, `admitted` or `running`) turn of the same
platform, workspace, conversation, `thread_key` and requester has a smaller
`(posted_at, turn_id)`. `posted_at` is the platform's message time, so a redelivered
earlier message, written after a later one, still runs first. Two requesters in one
thread do not wait for each other.

Two replicas cannot break the order. A turn one replica has leased stays `running`, so
every other replica's pick still skips the requester's later turns, and each pick takes
its row with `FOR UPDATE SKIP LOCKED`, so replicas never wait on each other.

A turn waiting behind the requester's earlier turn has not begun to wait for a slot:
when a turn ends (settled, or moved to `dead`), the store sets `queued_since` to the end
time on the requester's later open turns in the thread. A pick and `mark_admitted` keep
`queued_since`, a retry or a lapsed lease sets it to the turn's next attempt time, and
settling clears it.

## Leases, the reaper and the fence

- A pick sets `lease_until` to `store.lease_ttl_s` from now and counts an attempt.
- Every `lease_ttl_s / 3` the replica renews the leases of the turns it runs.
- Every `lease_ttl_s / 3`, with up to 20% jitter, the reaper returns `running` turns
  whose lease lapsed to `stored`, or to `dead` at `store.max_attempts`.
- Before every post, `fence` keeps the lease, or takes back a lapsed lease no other
  replica took. When another replica holds a live lease, the post is not made and the
  turn counts `lease_lost`. `Runner.post` is the one place a turn posts, so no post skips
  the fence: a slow replica still delivers its answer, and a replica whose turn was
  taken over posts nothing.

## Resume and the turn key

Every post carries the metadata `{type: "loom_answer", run_id, turn_id, part}`, with
`part` `answer` for the answer and `note` for any other sentence, and is recorded in the
turn's `marks.posted`.

A turn picked with more than one attempt, handed back by a drain, or sent back by
`chat-app replay` (reason `replayed`, its attempts reset) first asks the platform for the
answer posts of the turn at the answer target (`Adapter.find_post`, posts whose `part` is
`answer` only). When one exists, an earlier attempt posted the answer before it could
settle: the turn settles `posted` with the reason `found_post`, records the posts, and
asks Loom nothing. This runs before the admission check, in either pass. A note is never
taken for the answer.

Each question carries the turn id as its turn key (`loom.turn_key`; see
[turn keys](assistant.md#turn-keys)), so Loom runs one answer per turn whichever replica
asks:

- `409 ANSWER_ALREADY_STARTED` with reason `running`: another request runs the answer.
  The turn goes back to `admitted` with the reason `loom_running` and asks again after
  its backoff.
- `409 ANSWER_ALREADY_STARTED` with reason `completed`: the answer ended. When an answer
  post of the turn exists, the turn settles `posted`. Otherwise the app posts the
  `lost_answer` entry at the answer target, "I lost this answer while posting it; please
  ask again. Request <id>.", and settles `failed` with the reason `lost_answer`.

A cancelled turn closes its Loom stream, and Loom releases the turn key. A server that
does not read the turn key answers every request, so two replicas may both ask for one
turn; the fence still lets only the lease holder post.

## Messages

Every message the app posts is an entry of the message inventory,
`chat_app/loom_chat_app/messages.yaml`, a list of entries:

| Key          | What it holds                                                                                                                         |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------- |
| `id`         | the entry's name, `^[a-z][a-z0-9_]{0,47}$`, unique                                                                                    |
| `trigger`    | when the app posts it                                                                                                                 |
| `visibility` | who sees it: `thread` (the conversation), `private` (the asker alone), `dm` (the asker's direct conversation with the app) or `owner` |
| `template`   | one node per item: `text` (plain, escaped by the adapter), `markdown` (answer text) or `context` (small print)                        |
| `example`    | a value for each `{var}` the template names, and for no other key                                                                     |

The file is refused when an id repeats, a key, node kind or visibility is unknown, a var
is not a plain `{name}`, or the example's keys differ from the template's vars.

A post is rendered once into a neutral form and once into the platform's payload
(`inventory.render`):

1. `inventory.document` fills the vars into the entry's template: a `Document` of
   `Text`, `Markdown` and `Context` nodes (`renderer/ir.py`). A missing var or an
   unknown entry raises `InventoryError`.
2. The adapter's `render` turns the document into a `Payload`: the platform body, a
   plain-text fallback and the count of characters left out under the platform's limit.
3. The inventory seals the payload into a `Rendered`, which also keeps the entry, the
   place and the vars.

Every adapter posting method takes a `Rendered`, and building one without the seal
raises `TypeError`, as does `dataclasses.replace` on one unless the call passes the seal
again. Only `renderer/ir.py`, which makes the seal, and `inventory.py`, which uses it,
name it (`chat_app/tests/test_seal.py`), so nothing but an inventory entry can be
posted. A `Rendered` keeps its entry's visibility as its place: no call site names
another.

| Entry         | Visibility | Posted when                                                         |
| ------------- | ---------- | ------------------------------------------------------------------- |
| `answer`      | `thread`   | Loom's answer, once the stream completed                            |
| `lost_answer` | `thread`   | Loom answered 409 `completed` and no answer post of the turn exists |

## Drain

On SIGTERM or SIGINT the replica stops reading events and both pickers, and gives the
turns in flight `store.shutdown_grace_s` to end. It cancels the rest: each goes back to
the state it was picked from, `stored` or `admitted`, without counting the attempt, so
rolling restarts never move a healthy turn to `dead`. Then the background loops stop and
the store closes. An error that ends intake, such as a refused acknowledgement or the end
of the adapter's events, is logged as `intake_ended` with its class, drains the same way,
and the replica then exits with that error. When the adapter's events ended
(`intake.IntakeEnded`), `chat-app serve` exits 4 instead, so a supervisor that restarts
on failure starts it again.

## Store modes

| Mode     | Chosen by                                                  | Replicas    | Notes                                                                                                                                                                                                                            |
| -------- | ---------------------------------------------------------- | ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Postgres | `store.dsn_file` names a file holding the DSN              | two or more | a pool of `limits.inflight_per_replica` + 4 connections; the DSN is read at start; a connection error is `StoreUnavailable`                                                                                                      |
| Embedded | no `store.dsn_file`; the SQLite file `store.embedded_file` | exactly one | one connection on one worker thread; each call is one `BEGIN IMMEDIATE` transaction; WAL with `synchronous=FULL`; times are fixed-width ISO-8601 UTC text, so comparing them as strings compares the times; SQLite 3.37 or later |

A store's tables come from the numbered files under
`chat_app/loom_chat_app/store/migrations/<backend>/`. At start a replica applies each
file above the `schema_version` in `chat_app_meta`, then records the version: on
Postgres under a transaction-scoped advisory lock, so two replicas starting together
apply each file once, and on the embedded file in one `BEGIN IMMEDIATE` transaction.
Changes are additive, and a store a newer build migrated is used as it is, so two builds
can share one store during a rolling restart.

## Retention and forget

- Once an hour a replica tries to claim the daily `retention_sweep` row in
  `chat_app_meta`; one replica a day wins. It deletes turns and fallback feedback rows
  created more than `store.retention_days` ago, in batches of 1,000 rows.
- `chat-app forget --person ID [--workspace W]` deletes a person's turns and fallback
  feedback rows for the configured platform, in one workspace or all of them. `ID` is the
  person's platform member id.

## What the store never holds

The store has three tables: `chat_turns`, `chat_feedback_fallback` (a feedback value per
run and voter) and `chat_app_meta` (the schema version and the daily claims). Their rows
hold platform ids, enums, counts and times. No table holds message, question, answer or
note text: the answering pass reads the question from the platform, and a deleted
question settles `failed` with the reason `question_gone`. `marks` holds the platform
ids of the turn's posts only.

The app logs one JSON object per line on stderr. A line carries ids, enums, counts and
exception class names (`logs.FIELDS`), never message text, the requester's id or an
exception's message.

The app talks to no ClickHouse and touches no Loom table, so Loom's erasure census does
not cover it: `chat-app forget` and the retention sweep remove its rows.

## Metrics

The app records its metrics through the OpenTelemetry API, which records nothing until
a meter provider is installed.

| Metric                            | Kind    | What it counts                                                                      |
| --------------------------------- | ------- | ----------------------------------------------------------------------------------- |
| `loom.chat_app.turns{event}`      | counter | turns by event: `stored`, `duplicate`, `posted`, `failed`, `requeued`, `lease_lost` |
| `loom.chat_app.open_turns{state}` | gauge   | turns in `stored`, `admitted` and `running`                                         |
| `loom.chat_app.dead_turns`        | gauge   | turns in `dead`, each waiting for `chat-app replay`                                 |
| `loom.chat_app.in_flight`         | gauge   | turns this replica runs                                                             |
| `loom.chat_app.store_lag`         | gauge   | seconds the oldest due open turn has waited since its next attempt was due          |

## Invariants

- A turn row commits before its event is acknowledged.
- Only the answering pass asks Loom or posts an answer.
- A post is made only under the poster's lease (`fence`).
- Every post is an inventory entry, sealed by `inventory.render`.
- A requester's turns in one thread are answered in `(posted_at, turn_id)` order.
- A drain never counts an attempt.
- The app imports nothing from `server/` and talks to no ClickHouse.

## Related

- [Assistant design](assistant.md): the chat route and its turn keys.
- [Rolling upgrades](rolling-upgrades.md): how two builds share one deployment.
