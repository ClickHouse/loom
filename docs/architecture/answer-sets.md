# Answer sets

An assistant answer reads its home namespace and the namespaces its request names, or
the home namespace's default answer set when it names none, each only where the asker
may read it, and under an audience only where that audience may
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

The route names any other key of the `loom` object as `loom.<key>` in the
`X-Loom-Ignored-Args` header, and in a whole answer's `ignored_args` too, as an op names
an argument it does not read
([unknown fields](../reference/http-api.md#unknown-and-removed-fields)).

`@me` names the asker's personal collection. Names are stripped: a name of spaces is
dropped, an empty one is refused 422, and a repeated name counts once. `*`, a token's
claim on every namespace, names no one namespace: it is left out and counted, so a
session that claims `*` still reads only the names it lists. The home namespace counts
toward `settings.assistant_max_namespaces`; a request over it is refused 422
`VALIDATION_FAILED`, reason `namespaces_over_limit`, with the `count` it named and the
`limit`, before any spend. A list of more than 100 entries, the setting's ceiling, is
refused with the same reason before it is read. The set is never cut to fit: a cut would
answer from namespaces the asker did not choose to drop.

## The default set

A namespace or a collection holds `assistant_default_namespaces`: the namespaces an
answer on it reads besides itself when its request names none. An admin of the
namespace sets it through `namespace.register` or `collection.settings_set`:

```bash
loom namespace set docs assistant_default_namespaces=docs-public \
  assistant_default_namespaces=docs-restricted --apply
loom namespace set docs assistant_default_namespaces:='[]' --apply
```

A list sent replaces the stored one, `[]` clears it, and an omitted or null field keeps
it. Each name is stripped, and a name of spaces only, a repeat and the namespace itself
are dropped; an empty string fails the op's input model, 422. More than
`assistant_max_namespaces` counted with the namespace is refused 422
`VALIDATION_FAILED`, reason `namespaces_over_limit`. The list is stored as written and
never checked against the writer's reach: each answer applies its asker's checks to
every member (see "Choosing the set" below). The dashboard sets it on the Answers tab of
a namespace's or a collection's settings, and Ask AI's **Reads** chip starts from it within
the asker's namespace list and the collections they read, and sends the asker's choice as
`namespaces` ([dashboard](../features/dashboard.md)).

The request decides which list an answer reads:

| Request `namespaces` | The answer reads                                         |
| -------------------- | -------------------------------------------------------- |
| omitted or null      | the home namespace, then its default set                 |
| `[]`                 | the home namespace only                                  |
| a list               | the home namespace, then the list; the default is unread |

`@me` in a stored list names no one's personal collection: it is a namespace name like
any other. A default stored before the limit was lowered refuses the answer 422
`VALIDATION_FAILED`, reason `default_namespaces_over_limit`, with `count` and `limit`,
whose next step tells the asker an admin must shorten it. A default that cannot be read
refuses the answer 503 `BACKEND_UNAVAILABLE`; an answer never falls back to fewer
namespaces than its admin chose.

`namespace.get` and each `collection.list` entry serve the list. A caller who does not
administer the namespace is served only the members it reaches, and so is an admin under
an audience that narrows the request, so the setting never names a namespace its reader,
or the audience, cannot read. Only a caller served the whole set is served the
attribution opt-out list too, so a client that edits the set can tell it holds every
member. `namespace.get` also serves the deployment's `assistant_max_namespaces`, so a
client bounds a choice before it sends one.

The setting also decides where mined decisions are linked. Two namespaces whose default
sets list each other are each other's decision link scopes: mining one compares a new
decision with the other's mined decisions in a placement call, and a match writes a
`restates` or `revises` link between the two decisions, owned by the one said later, so
in either namespace. A namespace named by one side alone is no link scope
([lineage links](decision-lineage.md#lineage-links)).

## Choosing the set

The set is the home namespace first, then each named namespace (or member of the
default set) in order that passes two checks:

1. the asker's own read check admits it under the request's bound reach, which carries
   its audience (`server.knowledge.app.readable.readable_subset`); with auth off, the
   single user's names are checked as its answer token is, so a restricted namespace
   counts only where the user holds a grant;
2. the delegation that mints the answer's token can carry it: a delegated token never
   holds more than its parent, and reaches a collection as far as the asker's grants
   do: the asker's own and those of the asker's groups and of `everyone`, there or on a
   collection above it ([tokens](security.md#tokens); `server.auth.delegation.delegate`,
   `skip_refused`).
   So a collection shared with the asker through a group or with everyone joins the
   set as one the asker made does.

Both checks run over the names side by side, a few at a time, so a long set does not
wait for one read after another.

Every other name is left out and counted in `namespaces_unread_count`: a namespace that
does not exist, one the asker cannot read, one outside the audience, one whose check
could not be read and one the delegation cannot carry. The count never says which, so
an unknown name and an unreadable one leave the same answer, and an answer never
confirms that a namespace the asker cannot read exists. A home namespace the delegation
cannot carry refuses the answer, 403 `AUTH_INSUFFICIENT`, reason `no_read`.

### What the audience cut

A candidate, named by the request or taken from the default set, that the asker reads
and a narrowed audience does not is the answer's cut
(`server.assistant.app.runtime._audience_cut`). The gate's audience step notes such a
name once the asker's grants admit it (`server.auth.reach.withheld_namespaces`), before
the gate's label step, so the whole gate, its label step included, checks each noted
name again for the asker alone (`server.auth.reach.caller_only`): a name whose default
label the asker cannot read is not cut. A cut name is left out and counted as any other
name, and the answer's token serves nothing of it.

Each tool call of the answer holds the cut
(`server.knowledge.app.coverage_tally.AnswerCut`), and a document or memory search made
with the answer's token ranks the cut's candidates beside its page in a read of its own,
by each ranking that built the page: for documents the vector ranking, the word ranking
of a `search_mode: lexical` or `hybrid` search and the date order of an `order: recent`
search, with or without a literal (`contains`); for memories the fact leg.

A row of the set whose label set names a namespace of the cut is left out by the token's
label check, which refuses that namespace, though the asker reads it. Beside the cut's
read, each such search ranks those rows in a second read of its own: the call's label
sets are judged again with the cut's names counted as entries the asker holds
(`server.auth.namespace_labels.judged_for_asker`), and the rows of each set the asker
then holds and the token does not are ranked the same way over those rows alone. A set
that names no namespace of the cut, or one the asker does not read, is not among them.

Those reads run apart from the call (`coverage_tally.apart`): their label scopes, gate
checks and item loads use memos of their own, with the whole item budget, they serve,
pool and note nothing, and a check in one that could not verify counts nothing and
leaves the call's answer verified. The counts beside the legs of one document search,
which run at once, share their label scopes and gate checks, each count still loading
items in a memo of its own, and build each label scope once between them
(`namespace_labels.counts_share_scopes`, `shared_scope`): the token's own scope over
the cut, and the one judged for the asker, each with one gate check per label namespace
and one read of their incarnations. A count that takes a scope another count built
counts nothing when that build could not verify a check or read the label state, as the
count that built it does. Each count ranks as many candidates as the page holds, and
those ranked at or ahead of the row at the page's size in the same ranking, or every one
when that ranking holds fewer rows, are counted into the answer alone, never into a
result the model reads. Each leg of a fused (`hybrid`) document search reads three times
the page, and at least twenty rows, and its counts still rank against the page's size
(`HybridSearchQuery.page_k`): a candidate the leg ranks past the page is not counted,
though fusion may still leave out one it ranks within it. A document search that fetches
again, deeper, after leaving out stale rows counts nothing again. The answer's coverage
counts the cut's candidates under `withheld.audience` and the labelled rows under
`withheld.label`.

When the cut holds a ready live source with an approved spec, the coverage's leg named
`live` reads skipped for the audience, or partly searched where a search's live section
searched it whole, unless the request sent `live: false`. A `live` leg in any other state
(failed, refused for load, skipped or partly searched for another reason) keeps its
state and reason, and the legs of `live.query`, each named for its source, stay as they
read. No live source is read for the cut, so this note says that such a source exists,
not that it matched the question: where the answer's `live` leg is absent, searched
whole, or already skipped or partly searched for the audience, it is the one note an
asker whose cut matched nothing still gets. Either note tells the asker that the
audience withheld something (`loom.audience.asker_note`), and neither names a namespace,
source or title. The count makes the coverage incomplete, and its summary says only that
an empty result is no evidence of absence.

A name whose check was refused, failed or could not run is never cut. A count that the
pool has no free slot for, that fails or that runs past `coverage_tally.COUNT_WAIT_S`
counts nothing and marks nothing, and a memory search under `entity_type` counts nothing
of the cut. A document list, line search or count (`knowledge.list`, `knowledge.grep`,
`knowledge.query`) reads only the answer's home namespace, as it would for the asker
alone, so no namespace of the cut is in its scope, and it counts none of the rows its
label check leaves out. A read of the cut's live registrations that fails adds no live
note. An answer whose cut ranked nothing onto a page, holds no labelled row ranked onto
one and holds no live source that marks the `live` leg answers as one with no cut.

The counts of the cut and of the rows labelled with it are the two reads an answer's tool
calls make outside what its token reads. They are bounded three ways: they return counts
only, and serve no row, title or name; they run only for a request made with this
answer's token, in the process running the answer, inside the tool call the answer holds
the cut around (`coverage_tally.carried`); and the only names they take for the asker
beyond what the token holds are those the whole gate admitted for it when the answer
opened: a label set is judged for the asker by the token's own entries, the person
entries of the person the token reads as, without its audience, and those names. Their
cost: the asker's access to a cut name is not checked again, so access lost during the
answer (a grant revoked, a default label added) is still counted until it ends. The
alternatives cost more. A token that carried the cut would let every tool call read it
and serve its rows to the model. A check before each count would add a gate read to
every search of the answer for a number the asker could read a moment earlier.

## The answer's token

The answer's token is a viewer on exactly the set: delegated from the asker's token, or
minted for the single user with auth off. Under an audience it also carries the
audience principal, so each tool call is narrowed again by its op's own gate
([audience-scoped retrieval](../guides/audience-scoped-retrieval.md)). Spend, the
answer's concurrency slot and its ledger rows stay on the home namespace.

## Audiences

An audience comes from the `loom` object, the `X-Loom-Audience` header or the token's
own audience claim, resolved as the op gate resolves it (`server.auth.reach.resolve`).
The Python and TypeScript SDKs send it in both the object and the header, which name it
alike.
The chat route binds the resolved reach around admission, the set and the token, as the
op path does, and its ledger row, written once the answer ends, records the reach's bot
and audience as an op's row does. An audience-bound token works only where every
replica reads the claim: until every live replica has applied the audience migration,
an answer under an audience is refused 503 `OVERLOADED`, reason `rollout_incomplete`,
with `retry_after_s` 30. The reach read that fact when it was resolved
(`Reach.recorded`, from `server.core.instances.fleet_at_cached`), so an answer reads no
heartbeat of its own. An answer read as the asker waits for nothing.
`ops.capabilities.assistant_audience` reads `enforced`.

An answer under an audience is marked as mirrored as an answer for the asker alone is,
when its set holds a namespace with an active mirrored source. Which copies it reads is
the read plan's call for each tool call under the answer's token
(`server.knowledge.app.source_access.prepare`): under a narrowed reach, only those an
[audience admission](security.md#per-item-content-under-an-audience-bound-to-a-bot)
admits for the bot that asks, and none unless the request declared session protection.

An answer under an audience offers the model only the tools and inputs that audience's
gate serves. An op whose answer holds content and cannot keep it inside the audience's
read scope (`insights.query`, `namespace.summary` and `facts.traverse` among them) is
refused under an audience, so the answer neither offers it nor reads it for the host's
context, and its instructions do not name it
(`server.assistant.domain.instructions.for_tools`). Nor does a tool whose answer holds
content offer `user_id`: the gate serves no one user's rows under an audience, so such a
call naming it is refused before it is sent (`server.assistant.app.tools.Tools`).

## Tools over the set

| Op                                 | Reads                                                                                                                                    |
| ---------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `knowledge.get`, `insights.query`  | Any namespace of the set, named by `namespace` (offered as an enum when the set has more than one), the home one when omitted            |
| `knowledge.search`, `search.query` | The whole set in one call, sent as `namespaces`, home first, whatever the call sent                                                      |
| `live.query`                       | The approved operations and live sources of any namespace of the set, each call naming its own as the first part of its `op` or `source` |
| Every other op                     | The home namespace                                                                                                                       |

`knowledge.search` and `search.query` are the assistant connection's searches that read
several namespaces in one call (`ASSISTANT_SET_SEARCH_OPS`), so each search reads the
whole set; a search op added to the connection later that does the same joins them.
`knowledge.search` is among them because an answer outside corpus mode is not offered
`search.query` (`server.assistant.domain.context.ROSTER`): without it, that answer could
search the documents of its home namespace alone.

The catalogue an answer reads before it plans covers the whole set too: each
`knowledge.catalog` request reads up to 21 namespaces of it in set order, the first as
`namespace` and the rest as `namespaces`, under the answer's token, so its cards are
what the answer may read. A document source or a repository document set in any
namespace of the set puts the answer in corpus mode, and the catalogue in its prompt
names each source's namespace when they span more than one. The process keeps a
catalogue per set and per reader, audience included, so two sets or two audiences never
share one (`server.assistant.app.catalogue.read`). The guide of every namespace of the
set follows the catalogue in the answer's system block, the home namespace's first
([corpus context](assistant.md#corpus-context)).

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

Each surface carries the answer's `coverage`, which counts the candidates of the cut that
matched under `withheld.audience` and the rows of the set labelled with a namespace of
the cut under `withheld.label` ([what the audience cut](#what-the-audience-cut)).

The answer's ledger row, on either surface, records `out_namespaces_read`, the size of
the set, `out_namespaces_skipped`, the count left out, and `out_audience`, the kind of
audience it read for (`self` when none narrowed it): counts and a kind, never a name
([telemetry](../features/observability/telemetry.md)).

An answer of `assistant.ask` records its whole set as its run's reads
([runs](../features/runs.md)): its tool calls note what they serve in requests of their
own, and its text may hold an item of any namespace of the set, so a write made from it
is labelled from every one of them.

A build that does not read `namespaces`, an audience or `live` answers without these fields;
both SDKs then raise `NotAppliedError` in place of the answer
([unknown fields](../reference/http-api.md#unknown-and-removed-fields)).

## Rolling upgrades

The default set is a column of the namespace registry, `assistant_default_namespaces`.
Under the ClickHouse authority a replica of the previous build writes the registry row
without it, which resets a stored set; under the Postgres authority its upsert keeps a
column it does not name. Either way it answers a request with no `namespaces` from the
home namespace alone, so `namespace.register` and `collection.settings_set` refuse a
change of the set 503 `OVERLOADED`, reason `rollout_incomplete`, with `retry_after_s` 30,
until every live replica has applied the migration
(`server.auth.machines.require_fleet`). The previous build names the field in
`ignored_args`, so an SDK caller gets `NotAppliedError`, but answers 422
`VALIDATION_FAILED` to a `collection.settings_set` that sends no other setting.

A replica of the previous build ignores `namespaces`, naming it in
`ignored_args` on `assistant.ask`, and `loom.namespaces` and `loom.audience` on the chat
route; its answers read the home namespace and carry no `namespaces_read`, so an SDK
caller that named namespaces gets `NotAppliedError`. It refuses an audience sent in the
`X-Loom-Audience` header or a token claim before the answer starts, which is why the
SDKs send the audience in the header too: such a replica writes no text for the caller
alone to a host that asked for an audience. Rules 879 and 883 of
[rolling upgrades](rolling-upgrades.md) record what each build answers.

## Source entry points

- `server/assistant/domain/answer_set.py` (`candidates`, `assemble`): the set, pure.
- `server/assistant/app/answer_set.py` (`candidates`, `admit_audience`): the request's
  candidates or the default set's read, and the audience's fleet gate;
  `server/knowledge/app/readable.py` (`readable_subset`): the asker's gate.
- `server/identity/domain/answer_defaults.py` (`normalized`) and
  `server/identity/app/answer_defaults.py` (`admit`, `served`, `stored`): the default
  set's bound, fleet gate and reach-filtered reads.
- `server/assistant/app/runtime.py` (`open_answer`, `answer_token`, `_audience_cut`,
  `_cut_live`, `read_echo`).
- `server/knowledge/app/coverage_tally.py` (`AnswerCut`, `carrying`, `carried`,
  `rank_withheld`, `apart`), `server/knowledge/app/search.py` (`_count_cut`,
  `answer_counted`, `_asker_labelled`) and `server/memory/app/search/audience_count.py`
  (`_carried_reads`, `_asker_labelled`): the counts of the cut and of the rows labelled
  with it; `server/auth/namespace_labels.py` (`judged_for_asker`, `counts_share_scopes`,
  `shared_scope`): the label scopes those counts judge for the asker and share.
- `server/assistant/app/tools.py` (`Tools`, `Tools.allowed`, `Tools.forced`) and
  `server/operations/toolsets.py` (`ASSISTANT_SET_MEMBER_OPS`, `ASSISTANT_SET_SEARCH_OPS`).
- `server/assistant/app/agent.py` (`_mode`, `_guides`): the catalogue and guide reads
  over the set;
  `server/assistant/app/ledger_facts.py`: the ledger row's counts.
- `server/assistant/app/routes.py` (`ask_options`, `_reach`, `_Row`): the chat route's `loom`
  object, and the reach its ledger row records.
- `server/assistant/app/ask.py`: the run's reads of an `assistant.ask` answer.
- `server/settings/catalog.py` (`assistant_max_namespaces`).

## Invariants

- An answer's token serves exactly its set, and no tool call names a namespace outside
  it. The two reads outside the set, the counts of the answer's cut and of the rows
  labelled with it, serve nothing ([what the audience cut](#what-the-audience-cut)).
- A namespace left out is never named: not in the answer, a refusal or a tool error.
- Nothing of the answer's cut reaches its model or its text: only its coverage counts
  what matched.
- The asker's reach, audience included, bounds every namespace of the set.
- A request over the limit is refused whole, never cut.
- A setting never names, to a reader who does not administer the namespace, a namespace
  that reader cannot read, nor, under a narrowed audience, one the audience cannot read.

## Related

- [Assistant design](assistant.md)
- [Delegation](delegation.md)
- [Sharing](sharing.md)
- [Audience-scoped retrieval](../guides/audience-scoped-retrieval.md)
