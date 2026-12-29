"""Who made a code call and from where: its session, client, actor and origin, read from
the request's declared invocation values and its token, never from a body field that
names the actor."""

from __future__ import annotations

import re
from dataclasses import dataclass

from server.auth.aliases import subject_aliases
from server.auth.context import current_auth
from server.auth.own_namespace import person_behind
from server.auth.service_accounts import personal_tokens_of
from server.code.domain.clients import CLIENT_IDS, ID_RE
from server.core.principals import actor_for, is_platform, subject_in
from server.memory.app.provenance import label_actor, writer_actor
from server.memory.domain.trust import fold_principal
from server.observability import degradations, invocation
from server.observability.consumer import UI_CONSUMER, current_consumer

_SESSION = re.compile(ID_RE)


@dataclass(frozen=True, slots=True)
class CallIdentity:
    session_id: str  # the id rule (`ID_RE`), or "-" when the call named no session
    client: str  # one of CLIENT_IDS
    actor: str  # label_actor(): the case-folded principal, "-" with no auth
    origin: str  # tool | hook | unknown, or worker, which only the server binds


def code_call_identity(*, body_client: str = "", body_session: str = "") -> CallIdentity:
    """The identity of the current code call, each field by its first rule that holds.
    Reads context variables only, so a caller takes it before any deferred task."""
    session = body_session if _SESSION.fullmatch(body_session) else ""
    return CallIdentity(
        session_id=session or invocation.declared("conversation_id") or "-",
        client=_client(body_client),
        actor=label_actor(),
        origin=invocation.declared("origin") or "unknown",
    )


def _client(body_client: str) -> str:
    # Any letter case, as `request_repo.parse_request_client` reads the same header.
    for named in (body_client, invocation.declared("client")):
        if (client := named.lower()) in CLIENT_IDS:
            return client
    if invocation.declared("origin") == "hook":
        return "unknown"  # a hook too old to name its client
    if invocation.declared("transport") == "mcp":
        return "mcp"
    if current_consumer() == UI_CONSUMER:
        return "dashboard"
    return "sdk"


async def own_actor_spellings(org: str) -> list[str]:
    """Every folded actor spelling of the caller's principal, sorted, as rows store
    `label_actor()`; [] with no auth. A failed alias read narrows it to the subject."""
    # Lazy: the memory search module imports the code plane.
    from server.memory.app.search.trace import reader_actors

    return sorted({fold_principal(a) for a in await reader_actors(org, writer_actor())})


@dataclass(frozen=True, slots=True)
class OwnPrincipals:
    """Whose rows are the caller's own, in the two spellings the tables hold; both empty
    with no auth."""

    # Lower case, for a column that holds the token's bare subject; an operator in another
    # org's `platform:<subject>`.
    subjects: list[str]
    # Folded `human:<s>` and `process:<s>`, as `label_actor()` stores them; an operator in
    # another org's folded `platform:<subject>`.
    actors: list[str]


async def own_principals(org: str) -> OwnPrincipals:
    """The caller's principal in every spelling: its own, those of the person behind the
    credential, and that person's personal tokens, each of which is a principal of its own
    that no column ties to the person; an operator in another org its `platform:` spelling
    alone (`subject_in`). Unread tokens are left out and noted."""
    auth = current_auth()
    if auth is None or not auth.subject:
        return OwnPrincipals([], [])
    acting = subject_in(auth, org)
    if is_platform(acting):
        # An operator in another org has no alias or personal token there, and its rows
        # name it as `platform:<subject>`.
        return OwnPrincipals([acting.lower()], [fold_principal(acting)])
    person = person_behind(auth, org)
    spellings = await subject_aliases(org, person or acting)
    tokens: list[str] = []
    if person:
        try:
            tokens = await personal_tokens_of(org, sorted({s.lower() for s in spellings}))
        except Exception as e:  # noqa: BLE001 — own rows narrow to the spellings already read
            degradations.partial("identity", "personal_tokens_unread", e)
    people = [actor_for(s, is_service_account=False) for s in spellings] if person else []
    processes = [actor_for(t, is_service_account=True) for t in tokens]
    return OwnPrincipals(
        subjects=sorted({s.lower() for s in (auth.subject, *spellings, *tokens)}),
        actors=sorted(
            {*await own_actor_spellings(org), *map(fold_principal, (*people, *processes))}
        ),
    )
