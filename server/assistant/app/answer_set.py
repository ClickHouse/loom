"""What decides an answer's namespace set before its reads: whether an audience may be
answered yet, and the candidates, the request's names or the home namespace's default
answer set when it names none (`server.assistant.domain.answer_set`). Which candidates the
asker's gate admits is `readable_subset`'s; the delegation that carries them into the
answer token is `runtime.answer_token`'s."""

from __future__ import annotations

from collections.abc import Sequence

from server.assistant.domain import answer_set
from server.auth import machines, reach
from server.auth.jwt import AuthInfo
from server.core.ch import own_write_reads
from server.core.errors import BackendUnavailableError, LoomServerError, ValidationError
from server.identity.app import answer_defaults
from server.knowledge.app.readable import resolve_alias
from server.settings import settings


def admit_audience(answer_reach: reach.Reach | None) -> None:
    """An answer under a narrowed audience mints an audience-bound token, which waits
    until every live replica reads the claim: 503 `rollout_incomplete` until then, and
    while the fleet cannot be read. The reach read the fleet once it was resolved
    (`Reach.recorded`), so an answer reads no heartbeat of its own."""
    if answer_reach is not None and answer_reach.narrowed and not answer_reach.recorded:
        raise machines.rollout_refusal()


async def candidates(
    auth: AuthInfo, org: str, home: str, declared: Sequence[str] | None
) -> tuple[str, ...]:
    """The names the request declares, stripped, home first (`answer_set.candidates`); a
    request that declares none (None, not []) takes the home namespace's default answer
    set. `@me` is the asker's personal collection, resolved before names are deduplicated
    and counted; a caller with none keeps the alias, which the gate then leaves out and
    counts. Over `assistant_max_namespaces` refuses, 422: `namespaces_over_limit` for a
    request's names, `default_namespaces_over_limit` for a default stored under a higher
    limit, which only an admin can shorten. An unread default refuses, 503."""
    if declared is None:
        named, refusal = await _default(org, home), _default_over_limit
    else:
        named = [resolve_alias(auth, org, n, otherwise=n) for n in map(str.strip, declared)]
        refusal = _over_limit
    try:
        return answer_set.candidates(named, home=home, limit=int(settings.assistant_max_namespaces))
    except answer_set.OverLimit as e:
        raise refusal(e.count, e.limit) from None


async def _default(org: str, home: str) -> list[str]:
    """The home namespace's default answer set, read with sequential consistency, as
    `namespace.get` and `collection.list` read it: a change an admin made on another
    replica a moment ago holds at once. A failed read refuses: the answer never reads its
    home alone in the set's place. A coded error, such as a retryable 503 with its own
    wait, refuses as raised."""
    try:
        with own_write_reads():
            return await answer_defaults.stored(org, home)
    except LoomServerError:
        raise
    except Exception as e:  # an unread default refuses the answer, never narrows it
        raise BackendUnavailableError("the namespace's default answer set could not be read") from e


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


__all__ = ["admit_audience", "candidates"]
