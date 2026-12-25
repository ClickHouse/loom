"""The reads that decide an answer's namespace set: whether an audience may be answered
yet, the request's candidates, and which of them the asker's gate admits as reads under
the bound reach (`server.assistant.domain.answer_set`). The delegation that carries them
into the answer token is `runtime.answer_token`'s."""

from __future__ import annotations

from collections.abc import Sequence

from server.assistant.domain import answer_set
from server.auth import authz, machines, reach
from server.auth.gateway import personal_namespace
from server.auth.jwt import AuthInfo
from server.core.ch import get_client
from server.core.errors import IdentityIncompleteError, ValidationError
from server.operations.base import Role
from server.settings import settings


async def admit_audience(answer_reach: reach.Reach | None) -> None:
    """An answer under a narrowed audience mints an audience-bound token, which waits
    until every live replica reads the claim: 503 `rollout_incomplete` until then, and
    while the fleet cannot be read (`machines.require_fleet`)."""
    if answer_reach is not None and answer_reach.narrowed:
        await machines.require_fleet(get_client(), reach.AUDIENCE_MIGRATION)


def candidates(
    auth: AuthInfo, org: str, home: str, declared: Sequence[str] | None
) -> tuple[str, ...]:
    """The names the request declares, home first (`answer_set.candidates`). `@me` is the
    asker's personal collection, resolved before names are deduplicated and counted; a
    request over `assistant_max_namespaces` refuses, 422 `namespaces_over_limit`."""
    try:
        return answer_set.candidates(
            [_personal(auth, org, n) for n in declared] if declared is not None else None,
            home=home,
            limit=int(settings.assistant_max_namespaces),
        )
    except answer_set.OverLimit as e:
        raise _over_limit(e.count, e.limit) from None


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


def _personal(auth: AuthInfo, org: str, name: str) -> str:
    """`name`, with `@me` read as the asker's personal collection; a caller with none
    keeps the name, which the gate then leaves out."""
    try:
        return personal_namespace(auth, org, name.strip())
    except ValueError:
        return name


__all__ = ["admit_audience", "candidates", "readable"]
