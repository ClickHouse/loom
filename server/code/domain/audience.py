"""A repository's audience grants (docs/features/code-index/repositories.md#audience-grants).

Under an audience, code search serves the org-readable repositories to every audience of
the org, and a repository besides only to the groups its grants name (`group:<id>`), or,
once they name `public`, to every audience. The grants are set on the trunk, or on a
branch that keeps its own readers, by its maintainers or by an operator entry of the
deployment configuration. An operator entry's value is applied once per change by a
compare-and-set on the configuration generation (`config_decision`): a newer generation
writes its value, an older one writes nothing, and an equal one with another value writes
only what both allow.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, Literal

from server.core.principals import EVERYONE, GROUP, PUBLIC, principal_id

# not a setting: the wire bound of one repository's list
AUDIENCE_GRANTS_MAX: Final = 16

Source = Literal["op", "config"]


class AudienceGrantsError(ValueError):
    """A list that is not audience grants; `reason` names why."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def parse_audience_grants(values: Iterable[str]) -> tuple[str, ...]:
    """`values` as stored: sorted, without repeats, each stripped and lower-cased. Raises
    `AudienceGrantsError` for `everyone`, for a value that is neither `group:<id>` nor
    `public`, and for more than `AUDIENCE_GRANTS_MAX` entries."""
    out: set[str] = set()
    for raw in values:
        value = raw.strip().lower()
        if value == PUBLIC or principal_id(value, GROUP):
            out.add(value)
        elif value == EVERYONE:
            raise AudienceGrantsError(
                "audience_grants_everyone",
                "everyone is not an audience grant: org-readable code is served to every "
                "audience of the org; name group:<id> or public",
            )
        else:
            raise AudienceGrantsError(
                "audience_grants_spelling",
                f"{raw!r} is not group:<id> or public (a group is written group:{value or '<id>'})",
            )
    if len(out) > AUDIENCE_GRANTS_MAX:
        raise AudienceGrantsError(
            "audience_grants_too_many", f"at most {AUDIENCE_GRANTS_MAX} audience grants"
        )
    return tuple(sorted(out))


def entry_digest(org: str, namespace: str, grants: tuple[str, ...] | None) -> str:
    """The SHA-256 hex of an operator entry's audience grants, None for an entry that sets
    none: two replicas holding one configuration generation compare it."""
    body = {
        "org": org,
        "namespace": namespace,
        "audience_grants": None if grants is None else list(grants),
    }
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class Stored:
    """A repository's stored row: its grants, who set them, the configuration generation
    they were decided at, and the digest of the entry value applied ('' for a
    maintainer's)."""

    grants: tuple[str, ...]
    source: Source
    generation: int
    digest: str


@dataclass(frozen=True)
class Local:
    """This replica's operator entry: its grants (None when it sets no `audience_grants`),
    the deployment's configuration generation, and `entry_digest` of the grants."""

    grants: tuple[str, ...] | None
    generation: int
    digest: str


@dataclass(frozen=True)
class Decision:
    """What an operator entry writes: None for nothing, else the grants with the row's
    source, generation and digest. `drift`: this replica's value differs from the one
    stored at the same generation."""

    write: tuple[str, ...] | None
    source: Source = "config"
    generation: int = 0
    digest: str = ""
    drift: bool = False


NOTHING: Final = Decision(None)


def config_decision(local: Local, stored: Stored | None) -> Decision:
    """The compare-and-set of an operator entry's value over the stored row.

    An entry that sets no grants writes nothing over a maintainer's row, and releases a
    row the configuration wrote at its generation or an older one: `()`, owned by the
    maintainers again. An entry that sets grants writes them over no row or one of an
    older generation, the value the configuration already stored too, so the row carries
    the newer generation and no older configuration takes it back; over a newer
    generation it writes nothing (an older configuration during a rollout). At an equal
    generation another value is drift: only what both values allow is written, and only
    when that narrows the stored row."""
    if local.grants is None:
        if stored is None or stored.source == "op" or local.generation < stored.generation:
            return NOTHING
        return Decision((), "op", max(local.generation, stored.generation))
    if stored is None or local.generation > stored.generation:
        return Decision(local.grants, "config", local.generation, local.digest)
    if local.generation < stored.generation or local.digest == stored.digest:
        return NOTHING
    narrowed = tuple(g for g in stored.grants if g in local.grants)
    if narrowed == stored.grants:
        return Decision(None, drift=True)
    return Decision(narrowed, stored.source, stored.generation, stored.digest, drift=True)


__all__ = [
    "AUDIENCE_GRANTS_MAX",
    "NOTHING",
    "AudienceGrantsError",
    "Decision",
    "Local",
    "Source",
    "Stored",
    "config_decision",
    "entry_digest",
    "parse_audience_grants",
]
