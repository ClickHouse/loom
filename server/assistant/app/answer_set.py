"""The reads that decide an answer's namespace set: whether an audience may be answered
yet, the candidates (the request's names, or the home namespace's default answer set when
it names none), and which of them the asker's gate admits as reads under the bound reach
(`server.assistant.domain.answer_set`). The delegation that carries them into the answer
token is `runtime.answer_token`'s."""

from __future__ import annotations

from collections.abc import Sequence

from server.assistant.domain import answer_set
from server.auth import authz, machines, reach
from server.auth.gateway import personal_namespace
from server.auth.jwt import AuthInfo
from server.core.ch import get_client
from server.core.errors import (
    BackendUnavailableError,
    IdentityIncompleteError,
    LoomServerError,
    ValidationError,
)
from server.identity.app import answer_defaults
from server.operations.base import Role
from server.settings import settings


async def admit_audience(answer_reach: reach.Reach | None) -> None:
    """An answer under a narrowed audience mints an audience-bound token, which waits
    until every live replica reads the claim: 503 `rollout_incomplete` until then, and
    while the fleet cannot be read (`machines.require_fleet`)."""
    if answer_reach is not None and answer_reach.narrowed:
        await machines.require_fleet(get_client(), reach.AUDIENCE_MIGRATION)


async def candidates(
    auth: AuthInfo, org: str, home: str, declared: Sequence[str] | None
) -> tuple[str, ...]:
    """The names the request declares, home first (`answer_set.candidates`); a request
    that declares none (None, not []) takes the home namespace's default answer set. `@me`
    is the asker's personal collection, resolved before names are deduplicated and counted.
    Over `assistant_max_namespaces` refuses, 422: `namespaces_over_limit` for a request's
    names, `default_namespaces_over_limit` for a default stored under a higher limit, which
    only an admin can shorten. An unread default refuses, 503."""
    if declared is None:
        named, refusal = await _default(org, home), _default_over_limit
    else:
        named, refusal = [_personal(auth, org, n) for n in declared], _over_limit
    try:
        return answer_set.candidates(named, home=home, limit=int(settings.assistant_max_namespaces))
    except answer_set.OverLimit as e:
        raise refusal(e.count, e.limit) from None


async def _default(org: str, home: str) -> list[str]:
    """The home namespace's default answer set. A failed read refuses: the answer never
    reads its home alone in the set's place. A coded error, such as a retryable 503 with
    its own wait, refuses as raised."""
    try:
        return await answer_defaults.stored(org, home)
    except LoomServerError:
        raise
    except Exception as e:  # an unread default refuses the answer, never narrows it
        raise BackendUnavailableError("the namespace's default answer set could not be read") from e


async def readable(gate: AuthInfo, org: str, names: Sequence[str]) -> list[str]:
    """The home namespace (`names[0]`, authorized already, as an ask is:
    `runtime.authorize`), then each other name `gate` may read under the bound reach,
    which carries its audience. A refused, unverifiable or incomplete check leaves the
    name out, never naming it. `gate` is the credential the answer's tool calls are
    gated as: the asker's, or the single user's answer claims."""
    out = [names[0]]
    for name in names[1:]:
        try:
            await authz.check_authorized(gate, Role.VIEWER, org=org, namespace=name)
        except (PermissionError, IdentityIncompleteError):  # refused, or unverifiable
            continue
        out.append(name)
    return out


def _over_limit(count: int, limit: int) -> ValidationError:
    """The refusal of a request naming `count` namespaces, home included, past `limit`."""
    return ValidationError(
        f"the request names {count} namespaces, the home namespace included; "
        f"an answer reads at most {limit}",
        reason="namespaces_over_limit",
        count=count,
        limit=limit,
    )


def _default_over_limit(count: int, limit: int) -> ValidationError:
    """The refusal of an answer whose home's default answer set holds `count` namespaces
    with the home, past `limit`: the asker cannot shorten it."""
    return ValidationError(
        f"the home namespace's default answer set holds {count} namespaces with it; "
        f"an answer reads at most {limit}",
        reason="default_namespaces_over_limit",
        count=count,
        limit=limit,
    )


def _personal(auth: AuthInfo, org: str, name: str) -> str:
    """`name`, with `@me` read as the asker's personal collection; a caller with none
    keeps the name, which the gate then leaves out."""
    try:
        return personal_namespace(auth, org, name.strip())
    except ValueError:
        return name


__all__ = ["admit_audience", "candidates", "readable"]
