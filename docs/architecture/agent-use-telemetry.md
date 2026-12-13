# Agent-use telemetry

A code read op writes a row per call to `loom.code_search_trace`, and `code.outcome` writes
one to `loom.code_search_outcome`. Each row records who made the call: the session, the
client, the principal of the token and, on a trace row, whether an agent's tool or a hook
called. This page explains how the server derives each value, what the two tables hold,
how query text is stored, and how an erasure reaches the rows.

## Identity on a code call

`code_call_identity` (`server/code/app/call_identity.py`) reads the identity of the current
call from the request: the invocation values the transport bound from the request's
headers or its MCP `_meta.loom` (`server/observability/invocation.py`), the token, and the
consumer. It reads context variables only, so the trace writer calls it on the request path
and builds the row before its deferred insert. Each field takes the first rule that holds.

| Field        | Rule, first match wins                                                                                                                                                                                                                                                                                                                                                |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `session_id` | the conversation id the request declared (`X-Loom-Conversation-Id`, or `conversation_id` in `_meta.loom`); else `-`, which means unattributed                                                                                                                                                                                                                         |
| `client`     | the declared client (`X-Loom-Client`, or `client` in `_meta.loom`) when it is one of `CLIENT_IDS` in any letter case (`server/code/domain/clients.py`), stored lower-case; else `unknown` for a call a hook made (`X-Loom-Call-Origin: hook`) that names no client; else `mcp` for an MCP call; else `dashboard` for the dashboard's consumer (`loom-ui`); else `sdk` |
| `actor`      | the token's principal as `kind:subject`, case-folded (`label_actor` in `server/memory/app/provenance.py`); `-` with no token. Never read from the body                                                                                                                                                                                                                |
| `origin`     | the declared origin, `tool` or `hook`; `worker` for the server's own worker passes, which no caller can declare; else `unknown`                                                                                                                                                                                                                                       |

The client ids are `claude-code`, `codex`, `cursor`, `copilot`, `gemini`, `opencode`,
`mcp` (another MCP client), `sdk` (an SDK or a plain HTTP caller), `dashboard` and
`unknown` (a hook too old to name its client). A declared value outside the ids does not
name a client, and the rules after it decide. A declared id that does not match the
identifier rule (at most 128 ASCII letters, digits, `_`, `.`, `:` or `-`) is dropped by
the transport before it binds, so `session_id` is that rule's value or `-`.

The declared values are the caller's word. They grant no permission and choose no tenant:
a caller can label its own calls with any conversation or client, but not with another
principal, because `actor` comes from the token. The call's span carries the declared
conversation id as `gen_ai.conversation.id` and the declared client, as sent, as
`loom.call.client`; the client the rules above derive is on the row only
([monitoring](../operations/monitoring.md)).

A client that sends no conversation id leaves its calls unattributed: they keep their
client and actor and have `session_id = '-'`. Loom never guesses a session.

## Tables

The identity columns of `loom.code_search_trace`, after the columns that describe the
answer:

| Column       | Type                     | Default |
| ------------ | ------------------------ | ------- |
| `session_id` | `String`                 | `'-'`   |
| `client`     | `LowCardinality(String)` | `''`    |
| `actor`      | `LowCardinality(String)` | `''`    |
| `origin`     | `LowCardinality(String)` | `''`    |

`session_bloom_idx` and `actor_bloom_idx` are bloom-filter skip indexes on `session_id`
and `actor`, for a read of one session's calls and a read of a caller's own calls by
`actor`. They cover the parts written after the migration; older parts age out under the
table's 180-day TTL. The user erasure's predicate, `(user_id OR actor)`, reads the org's
rows whole: `user_id` has no index, and a skip index drops a granule from a disjunction
only when every arm is false in it.

`loom.code_search_outcome` holds the identity tuple the request named, `agent` (default
`'-'`) and `user_id` (default `'-'`), and the session, client and actor of the call, with
the same types and defaults as on a trace row. An outcome row has no `origin`.

A build that predates these columns names the columns it inserts, so its rows take the
defaults: no session, no client, no actor
([rolling upgrades](rolling-upgrades.md#the-rules), rule 229).

## Query text and redaction

A trace row stores the first 2,000 characters of the query the op was sent and the
answer-changing arguments (`args_json`), as given, on every namespace that is not
restricted. A restricted namespace's row stores the query's digest (`digest_text` in
`server/identity/app/restricted_access.py`), no returned path and no path prefix, reduces
path-shaped arguments to their count, and sets `redacted = 1`. No capture-consent setting
changes what is stored: the retrieval-pair export (`loom code export-pairs`) reads the
stored query text, and `code.outcome` the stored arguments of the answer it names
(`server/code/app/outcome.py`).

The identity columns hold no content: an id, a client id, a principal and an origin. A
restricted row keeps them, so the ledger still says who asked.

## Erasure

Both tables are covered by the census (`server/erasure/store/census.py`) and by one saga
step in the `namespace` and `user_id` scopes, `code_search_trace.delete`
(`server/erasure/store/steps_ledgers.py`). A `session` erasure leaves them.

- A `namespace` erasure deletes every trace and outcome row of the namespace.
- A `user_id` erasure deletes the rows filed under the user id and the rows made with a
  token of the user: `CODE_CALLER` in `server/erasure/store/predicates.py`,
  `(user_id = {uid} OR actor IN {label_actors})`. `label_actors` spells each of the user's
  spellings (`folded_spellings`, every spelling the directory ties to the user) as a
  person, as an end user and as a service account, case-folded as `label_actor` stamps
  them. Most code calls name no user id, so the `actor` match is what reaches the calls a
  person made through a coding agent.
- The step deletes every matching row it finds. The census counts the matching rows up to
  the second the erasure was recorded in (`CODE_CALLER_UP_TO`), so a call the user makes
  while the saga runs does not fail it, as for
  [read receipts](read-receipts.md#erasure).
- Both tables are plain MergeTree tables with no projection, deleted with
  `ALTER TABLE … DELETE`.

A row an older build wrote has `actor = ''` and is reached by its `user_id` or by its
namespace only. An erasure the older build runs deletes trace rows by `user_id` alone
and leaves outcome rows; [rolling upgrades](rolling-upgrades.md#the-rules) rule 229 says
when to file such an erasure again.

## Invariants

- `actor` comes from the token, never from a request body.
- A trace or outcome write never fails the op it describes: the insert is fire-and-forget
  and a failure is logged at debug.
- Query text is stored as described above whatever the capture settings say; a restricted
  namespace stores its digest.

## Source entry points

- `server/code/app/call_identity.py` (`code_call_identity`, `CallIdentity`)
- `server/code/domain/clients.py` (`CLIENT_IDS`, `ID_RE`)
- `server/code/app/common.py` (`schedule_code_trace`, `TRACE_COLUMNS`,
  `schedule_code_trace_validation_failure`)
- `server/code/app/outcome.py` (`handle_code_outcome`)
- `server/erasure/store/steps_ledgers.py` (`delete_code_search_trace_by_user`),
  `server/erasure/app/saga_steps.py` (`_step_delete_code_search_trace_by_user`)

## Related

- [Code index architecture](code-index-architecture.md#storage)
- [Retention and erasure](../features/memory/retention-and-erasure.md)
- [Rolling upgrades](rolling-upgrades.md)
- [Monitoring](../operations/monitoring.md)
