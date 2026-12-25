# Answer sets

An assistant answer reads its home namespace and the namespaces its request names, each
only where the asker may read it, and under an audience only where that audience may
read it too. This page explains how an answer's set is chosen, what its token holds,
how its tools read the set, and what the answer says back about it.

## Naming more namespaces

`assistant.ask` takes `namespaces`, the namespaces to read besides the home namespace,
in order. The chat route, `POST /v1/assistant/chat/completions`, takes the same field
in the body's `loom` object, beside the audience:

```json
{
  "messages": [{ "role": "user", "content": "When do deploys freeze?" }],
  "loom": { "namespaces": ["docs-public", "@me"], "audience": "group:support" }
}
```

`@me` names the asker's personal collection. Blank names are dropped and a repeated name
counts once. The home namespace counts toward `settings.assistant_max_namespaces`; a
request over it is refused 422 `VALIDATION_FAILED`, reason `namespaces_over_limit`, with
the `count` it named and the `limit`, before any spend. The set is never cut to fit: a
cut would answer from namespaces the asker did not choose to drop.

## Choosing the set

The set is the home namespace first, then each named namespace in request order that
passes two checks:

1. the asker's own read check admits it under the request's bound reach, which carries
   its audience (`server.assistant.app.answer_set.readable`); with auth off, the
   single user's names are checked as its answer token is, so a restricted namespace
   counts only where the user holds a grant;
2. the delegation that mints the answer's token can carry it: a delegated token never
   holds more than its parent (`server.auth.delegation.delegate`, `skip_refused`).

Every other name is left out and counted in `namespaces_unread_count`: a namespace that
does not exist, one the asker cannot read, one outside the audience, one whose check
could not be read and one the delegation cannot carry. The count never says which, so
an unknown name and an unreadable one leave the same answer, and an answer never
confirms that a namespace the asker cannot read exists. A home namespace the delegation
cannot carry refuses the answer, 403 `AUTH_INSUFFICIENT`, reason `no_read`.

## The answer's token

The answer's token is a viewer on exactly the set: delegated from the asker's token, or
minted for the single user with auth off. Under an audience it also carries the
audience principal, so each tool call is narrowed again by its op's own gate
([audience-scoped retrieval](../guides/audience-scoped-retrieval.md)). Spend, the
answer's concurrency slot and its ledger rows stay on the home namespace.

## Audiences

An audience comes from the `loom` object, the `X-Loom-Audience` header or the token's
own audience claim, resolved as the op gate resolves it (`server.auth.reach.resolve`).
The chat route binds the resolved reach around admission, the set and the token, as the
op path does. An audience-bound token works only where every replica reads the claim:
until every live replica has applied the audience migration, an answer under an
audience is refused 503 `OVERLOADED`, reason `rollout_incomplete`, with `retry_after_s`
30 (`server.auth.machines.require_fleet`). An answer read as the asker waits for
nothing. `ops.capabilities.assistant_audience` reads `enforced`.

An answer under an audience reads no mirrored document: a mirror read takes the plain
plan under a narrowed reach (`server.knowledge.app.source_access.prepare`), so the
answer is never marked as mirrored.

## Tools over the set

| Op                                | Reads                                                                                                                         |
| --------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `knowledge.get`, `insights.query` | Any namespace of the set, named by `namespace` (offered as an enum when the set has more than one), the home one when omitted |
| `knowledge.search`                | The whole set in one call: the home namespace as `namespace` and the rest as `namespaces`, whatever the call sent             |
| `live.query`                      | The approved operations of any namespace of the set, each call naming its own as the first part of its `op`                   |
| Every other op                    | The home namespace                                                                                                            |

A call naming a namespace outside what its op reads, or a `live.query` call whose
operation belongs to a namespace outside the set, is refused before it is sent,
`ASSISTANT_UPSTREAM_FAILED`, reason `namespace_not_in_set`; the message names only the
namespaces the tool may read. A tool of an answer over its home namespace alone takes
no `namespace` input. Each model turn is judged against every namespace
of the set, since a tool result may hold text from any of them.

A citation names the namespace its read found the item in (`namespace`). A document
citation's display fields are completed from the item's live row in that namespace, and
only within the set.

## What an answer says back

| Surface                  | Fields                                                                                                                          |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------- |
| `assistant.ask`          | `namespaces_read` (the home namespace first), `namespaces_unread_count`, `audience` when one was sent, `live` when one was sent |
| Chat route, whole answer | The same fields on the response                                                                                                 |
| Chat route, stream       | The same fields on the `loom.citations` event                                                                                   |

A build that does not read `namespaces`, an audience or `live` answers without these fields;
both SDKs then raise `NotAppliedError` in place of the answer
([unknown fields](../reference/http-api.md#unknown-and-removed-fields)).

## Rolling upgrades

No schema changes. A replica of the previous build ignores `namespaces`, naming it in
`ignored_args` on `assistant.ask`, ignores the chat route's `loom` object, and refuses an
audience itself; its answers read the home namespace and carry no `namespaces_read`, so
an SDK caller that named namespaces gets `NotAppliedError`.

## Source entry points

- `server/assistant/domain/answer_set.py` (`candidates`, `assemble`): the set, pure.
- `server/assistant/app/answer_set.py` (`candidates`, `readable`, `admit_audience`): the
  asker's gate and the audience's fleet gate.
- `server/assistant/app/runtime.py` (`open_answer`, `answer_token`, `read_echo`).
- `server/assistant/app/tools.py` (`Tools.allowed`, `Tools.forced`) and
  `server/operations/toolsets.py` (`ASSISTANT_SET_MEMBER_OPS`, `ASSISTANT_SET_SEARCH_OPS`).
- `server/assistant/app/routes.py` (`_options`, `_reach`): the chat route's `loom` object.
- `server/settings/catalog.py` (`assistant_max_namespaces`).

## Invariants

- An answer's token reads exactly its set, and no tool call names a namespace outside it.
- A namespace left out is never named: not in the answer, a refusal or a tool error.
- The asker's reach, audience included, bounds every namespace of the set.
- A request over the limit is refused whole, never cut.

## Related

- [Assistant design](assistant.md)
- [Delegation](delegation.md)
- [Sharing](sharing.md)
- [Audience-scoped retrieval](../guides/audience-scoped-retrieval.md)
