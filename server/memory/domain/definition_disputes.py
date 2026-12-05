"""The names a namespace's current definitions disagree on. Pure.

A claim is a live namespace-wide `definition` row under a `definition/` key, with valid
names and not labelled `high`, shared or not. A dispute is two or more claims that hold a
name and whose text is not all equal: the folded `body` when it is a string, else the
served hash of the whole value. Case, spacing, aliases and any other field make none.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.hashing import served_content_sha256
from server.memory.domain.definition_check import liveness_lapse
from server.memory.domain.definitions import (
    DEFINITION_KEY_PREFIX,
    definition_names,
    fold_name,
    written_names,
)
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.sensitivity import HIGH


@dataclass(frozen=True)
class Claim:
    memory_key: str
    memory_id: str
    version: int
    # The hash `memory.promote` takes as `approved_sha256`.
    content_sha256: str
    term: str  # as written
    aliases: tuple[str, ...]  # as written
    body: str | None  # None when the value's `body` is not a string
    names: frozenset[str]  # folded
    # What two claims are compared on: the folded body, or the hash of a value without one.
    text: tuple[str, str]


@dataclass(frozen=True)
class Dispute:
    names: tuple[str, ...]  # folded, sorted: every name exactly these claims hold
    claims: tuple[Claim, ...]  # two or more, by key


def claim_of(
    *,
    memory_key: str,
    memory_id: str,
    version: int,
    memory_type: str,
    value: Any,
    sensitivity: str,
    status: str,
    invalid_at: datetime | None,
    expires_at: datetime | None,
    valid_to: datetime | None,
    now: datetime,
) -> Claim | None:
    """The claim a namespace-wide row's head makes, or None when it makes none: another
    type or key prefix, not live (`liveness_lapse`, as `memory.promote` judges it),
    labelled `high`, or no valid names. The times are naive UTC."""
    if memory_type != DEFINITION or not memory_key.startswith(DEFINITION_KEY_PREFIX):
        return None
    if sensitivity == HIGH:
        return None
    live = liveness_lapse(
        status=status, invalid_at=invalid_at, expires_at=expires_at, valid_to=valid_to, now=now
    )
    names = definition_names(value) if live is None else None
    if names is None:
        return None
    term, *aliases = written_names(value)
    body = value.get("body")
    sha256 = served_content_sha256(value)
    return Claim(
        memory_key=memory_key,
        memory_id=memory_id,
        version=version,
        content_sha256=sha256,
        term=term,
        aliases=tuple(aliases),
        body=body if isinstance(body, str) else None,
        names=frozenset(names),
        text=("body", fold_name(body)) if isinstance(body, str) else ("value", sha256),
    )


def name_groups(
    held: Mapping[str, Set[str]], *, only: str | None = None
) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    """The folded names two or more keys of `held` (key to its names) hold, as
    `(names, keys)`, both sorted: names the same keys hold are one group, and the groups
    come in the order of their first name. `only` keeps the group that holds that name."""
    holders: dict[str, set[str]] = {}
    for key, names in held.items():
        for name in names:
            holders.setdefault(name, set()).add(key)
    groups: dict[frozenset[str], list[str]] = {}
    for name in sorted(holders):
        if len(holders[name]) > 1:
            groups.setdefault(frozenset(holders[name]), []).append(name)
    return [
        (tuple(names), tuple(sorted(keys)))
        for keys, names in groups.items()
        if only is None or only in names
    ]


def dispute_candidates(claims: Iterable[Claim], *, only: str | None = None) -> list[Dispute]:
    """The disputes among `claims` (one per key), by first name: each group of
    `name_groups` whose claims do not all hold the same text. No claim is preferred."""
    by_key = {c.memory_key: c for c in claims}
    out: list[Dispute] = []
    for names, keys in name_groups({k: c.names for k, c in by_key.items()}, only=only):
        held = tuple(by_key[k] for k in keys)
        if len({c.text for c in held}) > 1:
            out.append(Dispute(names=names, claims=held))
    return out
