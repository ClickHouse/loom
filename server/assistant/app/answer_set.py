"""What decides an answer's namespace set before its reads: whether an audience may be
answered yet, and the request's candidates (`server.assistant.domain.answer_set`). Which
candidates the asker's gate admits is `readable_subset`'s; the delegation that carries
them into the answer token is `runtime.answer_token`'s."""

from __future__ import annotations

from collections.abc import Sequence

from server.assistant.domain import answer_set
from server.auth import machines, reach
from server.auth.jwt import AuthInfo
from server.core.errors import ValidationError
from server.knowledge.app.readable import resolve_alias
from server.settings import settings


def admit_audience(answer_reach: reach.Reach | None) -> None:
    """An answer under a narrowed audience mints an audience-bound token, which waits
    until every live replica reads the claim: 503 `rollout_incomplete` until then, and
    while the fleet cannot be read. The reach read the fleet once it was resolved
    (`Reach.recorded`), so an answer reads no heartbeat of its own."""
    if answer_reach is not None and answer_reach.narrowed and not answer_reach.recorded:
        raise machines.rollout_refusal()


def candidates(
    auth: AuthInfo, org: str, home: str, declared: Sequence[str] | None
) -> tuple[str, ...]:
    """The names the request declares, stripped, home first (`answer_set.candidates`).
    `@me` is the asker's personal collection, resolved before names are deduplicated and
    counted; a caller with none keeps the alias, which the gate then leaves out and counts.
    A request over `assistant_max_namespaces` refuses, 422 `namespaces_over_limit`."""
    resolved: list[str] | None = None
    if declared is not None:
        resolved = [resolve_alias(auth, org, n, otherwise=n) for n in map(str.strip, declared)]
    try:
        return answer_set.candidates(
            resolved,
            home=home,
            limit=int(settings.assistant_max_namespaces),
        )
    except answer_set.OverLimit as e:
        raise ValidationError(
            f"the request names {e.count} namespaces, the home namespace included; "
            f"an answer reads at most {e.limit}",
            reason="namespaces_over_limit",
            count=e.count,
            limit=e.limit,
        ) from None


__all__ = ["admit_audience", "candidates"]
